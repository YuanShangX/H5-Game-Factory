"""Release provenance shared by packaging, verification, play and download."""

import os
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models import Asset, Build, BuildAsset, Release, TestResult, TestRun
from app.errors import AppError
from app.harness.archive import ArchiveError, read_archive, unpack, validate_names
from app.harness.files import checked, fingerprint, manifest
from app.production.assets import original
from app.production.evidence import verify_report


def archive_path(root: Path, build: Build) -> Path:
    expected = f"games/{build.game_id}/builds/{build.id}/game.zip"
    if build.kind != "zip" or build.path != expected:
        raise ArchiveError("该构建没有有效的 ZIP 路径")
    return checked(root, expected)


def passed(db: Session, build: Build, key: UUID, scope: str) -> tuple[TestRun, list[TestResult]]:
    valid = db.scalar(
        text("SELECT id FROM passed_tests WHERE id=:id AND build_id=:build AND scope=:scope"),
        {"id": key, "build": build.id, "scope": scope},
    )
    if valid is None:
        raise AppError(409, "report_mismatch", "指定构建缺少同一版本的已通过报告")
    report = db.get(TestRun, key)
    rows = list(db.scalars(select(TestResult).where(TestResult.test_run_id == key)))
    return report, rows


def materials(db: Session, build: Build) -> dict[str, Asset]:
    return {
        name: a
        for name, a in db.execute(
            select(BuildAsset.package_path, Asset)
            .join(Asset, Asset.id == BuildAsset.asset_id)
            .where(BuildAsset.build_id == build.id)
        )
    }


def verify_materials(root: Path, assets: dict[str, Asset], files: dict[str, str]):
    if {n: v for n, v in files.items() if n.startswith("assets/")} != {
        n: a.digest for n, a in assets.items()
    }:
        raise ArchiveError("构建文件与素材清单不一致")
    for name, asset in assets.items():
        if original(root, asset).suffix != Path(name).suffix:
            raise ArchiveError("素材类型与打包位置不一致")


@dataclass(frozen=True)
class Product:
    build: Build
    raw: bytes
    files: dict[str, str]


def load_product(sessions, root: Path, build_id: UUID) -> Product:
    with sessions() as db:
        release = db.get(Release, build_id)
        if not release:
            raise AppError(404, "release_missing", "未找到已验收的成品")
        build = db.get(Build, release.build_id)
        preview = db.get(Build, build.source_preview_id)
        if not preview or preview.git_commit != build.git_commit or preview.kind != "preview":
            raise ArchiveError("成品与源码版本不一致")
        polished = passed(db, preview, build.source_test_run_id, "polish")
        accepted = passed(db, build, release.test_run_id, "package")
        assets = materials(db, build)
        previous = materials(db, preview)
    if {k: a.id for k, a in previous.items()} != {k: a.id for k, a in assets.items()}:
        raise ArchiveError("成品的素材版本与精修预览不一致")
    verify_report(root, build.game_id, *polished)
    evidence = verify_report(root, build.game_id, *accepted)
    receipt = evidence["environment"].get("archive", {})
    hashes = receipt.get("files")
    if (
        not isinstance(hashes, dict)
        or fingerprint(hashes) != preview.digest
        or receipt.get("sha256") != build.digest
        or receipt.get("source_preview_id") != str(preview.id)
        or receipt.get("source_test_run_id") != str(build.source_test_run_id)
    ):
        raise ArchiveError("缺少与精修报告一致的正式包解压记录")
    validate_names(hashes)
    verify_materials(root, assets, hashes)
    data = read_archive(archive_path(root, build), build.digest)
    return Product(build, data, hashes)


def cached_site(root: Path, product: Product) -> Path:
    """Serve only through the read-only preview host. Never use this cache for acceptance."""
    b = product.build
    parent = checked(root, f"games/{b.game_id}/cache/{b.id}")
    parent.mkdir(parents=True, exist_ok=True)
    folder = checked(parent, b.digest)
    if folder.is_dir():
        if manifest(folder) == product.files:
            return folder
        # Preserve the damaged copy separately. Only the immutable ZIP is authoritative.
        quarantine = checked(parent, "invalid-" + uuid4().hex)
        with suppress(FileNotFoundError):  # Another API process may have retired this copy.
            os.rename(folder, quarantine)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        site = Path(temp) / "site"
        if unpack(product.raw, site, product.files):
            raise ArchiveError("成品解压清单不完整")
        try:
            os.rename(site, folder)
        except OSError:
            if not folder.is_dir() or manifest(folder) != product.files:
                raise
    return folder
