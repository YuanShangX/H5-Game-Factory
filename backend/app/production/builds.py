"""Commit immutable artifacts under a new build id. Registration never publishes a preview."""

import os
import shutil
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.db.models import Asset, Build, BuildAsset, Game
from app.errors import AppError
from app.harness.context import Context, authorized
from app.harness.files import checked, fingerprint, manifest
from app.production.assets import Reference, original


def verify_assets(ctx: Context, refs: list[Reference]) -> dict[str, Path]:
    with ctx.sessions() as db:
        items = {
            a.id: a for a in db.scalars(select(Asset).where(Asset.id.in_([r.id for r in refs])))
        }
    sources = {}
    for ref in refs:
        row = items.get(ref.id)
        if not row or row.digest != ref.digest or ref.path in sources:
            raise AppError(409, "manifest_mismatch", "素材引用有冲突或内容已变更")
        path = original(ctx.settings.data_root, row)
        if ref.path != f"assets/{ref.key}{path.suffix}":
            raise AppError(409, "manifest_path", "素材包内位置无效")
        sources[ref.path] = path
    return sources


def prepare_preview(
    ctx: Context, files: dict[str, str], refs: list[Reference]
) -> tuple[UUID, Path, str]:
    sources = verify_assets(ctx, refs)
    build_id = uuid4()
    parent = checked(ctx.settings.data_root, f"games/{ctx.game_id}/builds")
    parent.mkdir(parents=True, exist_ok=True)
    final = checked(parent, f"{build_id}/preview")
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        folder = Path(temp) / "preview"
        folder.mkdir()
        for name, content in files.items():
            checked(folder, name).write_bytes(content.encode())
        for name, source in sources.items():
            target = checked(folder, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        hashes = manifest(folder)
        if any(hashes.get(r.path) != r.digest for r in refs):
            raise AppError(409, "asset_corrupt", "复制后素材与原件摘要不符")
        final.parent.mkdir()
        os.rename(folder, final)
    return build_id, final, fingerprint(hashes)


def register(
    ctx: Context,
    build_id: UUID,
    path: Path,
    digest: str,
    commit: str,
    refs: list[Reference],
    *,
    boot_ok: bool,
    report_id: UUID | None = None,
) -> int:
    with ctx.sessions.begin() as db:
        task = authorized(db, ctx.claim)
        db.get(Game, ctx.game_id, with_for_update=True)
        if task.plan_id != ctx.plan.id or (
            report_id and task.candidate_build_id != ctx.candidate.id
        ):
            raise AppError(409, "plan_mismatch", "当前候选或冻结方案已更新")
        version = 1 + (
            db.scalar(select(func.max(Build.version_no)).where(Build.game_id == ctx.game_id)) or 0
        )
        row = Build(
            id=build_id,
            game_id=ctx.game_id,
            task_id=task.id,
            req_no=task.req_no,
            version_no=version,
            plan_id=ctx.plan.id,
            run_id=ctx.claim.run_id,
            kind="zip" if report_id else "preview",
            git_commit=commit,
            path=path.relative_to(ctx.settings.data_root).as_posix(),
            digest=digest,
            boot_ok=boot_ok,
            source_preview_id=ctx.candidate.id if report_id else None,
            source_test_run_id=report_id,
        )
        db.add(row)
        db.flush()
        for ref in refs:
            asset = db.get(Asset, ref.id)
            if not asset or not asset.permitted or asset.digest != ref.digest:
                raise AppError(409, "asset_invalid", "素材许可或内容有变动，禁止构建")
            db.add(BuildAsset(build_id=build_id, asset_id=ref.id, package_path=ref.path))
        db.flush()
        return version


def preview_path(root: Path, build: Build) -> Path:
    if build.kind != "preview" or build.path != f"games/{build.game_id}/builds/{build.id}/preview":
        raise AppError(409, "invalid_preview", "此版本缺少有效的预览目录")
    location = checked(root, build.path)
    if not (location / "index.html").is_file() or fingerprint(manifest(location)) != build.digest:
        raise AppError(409, "preview_changed", "预览产物缺失或内容已变化")
    return location
