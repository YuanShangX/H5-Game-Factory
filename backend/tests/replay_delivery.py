"""Replay all frozen game scenarios against delivered ZIPs without creating a task or billing AI."""

import argparse
import asyncio
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db.connection import BACKEND, build_engine, session_factory
from app.db.models import Build, Plan, Release
from app.errors import AppError
from app.harness.archive import read_archive, unpack
from app.harness.files import atomic_write, checked, fingerprint, manifest, sha
from app.harness.trials import run_trials
from app.production.brief import encode
from app.production.releases import Product, load_product
from app.production.reports import frozen_contract
from app.production.spatial import measure
from app.production.spec import FrozenPlan
from tests.verify_acceptance import require, verify_replay


class Download(BaseModel):
    build_id: UUID
    report: UUID
    filename: str = Field(min_length=5, max_length=128, pattern=r"^[^/\\]+\.zip$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(gt=0)
    files: int = Field(gt=0)


class DeliveryIndex(BaseModel):
    downloads: list[Download] = Field(min_length=1)


def read_downloads(index: Path) -> list[dict]:
    try:
        rows = DeliveryIndex.model_validate_json(index.read_bytes(), strict=True).downloads
    except ValidationError as exc:
        field = ".".join(map(str, exc.errors(include_input=False)[0]["loc"]))
        raise ValueError(f"下载清单格式错误，{index.name} 的 {field or 'JSON'}") from exc
    for label, values in (
        ("构建编号", {r.build_id for r in rows}),
        ("文件名", {r.filename.casefold() for r in rows}),
        ("报告编号", {r.report for r in rows}),
    ):
        require(len(values) == len(rows), f"下载清单的{label}重复")
    return [r.model_dump(mode="json") for r in rows]


@dataclass(frozen=True)
class Replay:
    """A published build has no worker lease. Recheck the actual delivery before sampling."""

    sessions: sessionmaker[Session]
    settings: Settings
    candidate: Build
    archive: Path
    report_id: UUID

    @property
    def game_id(self) -> UUID:
        return self.candidate.game_id

    def check(self):
        with self.sessions() as db:
            release = db.get(Release, self.candidate.id)
            require(
                release and release.test_run_id == self.report_id,
                f"{self.archive.name} 的验收报告编号",
            )
        read_archive(self.archive, self.candidate.digest)

    def emit(self, kind, **payload):
        print(self.archive.name, kind, payload["summary"], flush=True)

    def contract(self) -> FrozenPlan:
        with self.sessions() as db:
            plan = db.get(Plan, self.candidate.plan_id)
            return frozen_contract(db, plan, self.candidate, "package")


def open_delivery(
    sessions, settings, delivery: Path, item: dict
) -> tuple[Replay, Product, FrozenPlan]:
    """Apply the same provenance checks to full and standalone HTTP replays."""
    key = UUID(item["build_id"])
    name = item["filename"]
    path = checked(delivery, name)
    require(path.parent == delivery and path.suffix == ".zip", name)
    product = load_product(sessions, settings.data_root, key)
    raw = read_archive(path, item["sha256"])
    require(raw == product.raw and len(raw) == item["bytes"], f"{name} 与入库原件不一致")
    require(len(product.files) == item["files"], f"{name} 的文件数量")
    source = Replay(sessions, settings, product.build, path, UUID(item["report"]))
    source.check()
    # Both are byte-identical. Exercise the actual file supplied for delivery.
    return source, Product(product.build, raw, product.files), source.contract()


async def replay_one(sessions, settings, delivery: Path, folder: Path, item: dict) -> dict:
    source, product, plan = open_delivery(sessions, settings, delivery, item)
    key, name = product.build.id, item["filename"]
    cases = dict(plan.cases())
    evidence = checked(folder, str(key))
    evidence.mkdir()
    site_digest = fingerprint(product.files)
    print(f"{name} 开始复跑 {len(cases)} 项", flush=True)

    async def progress(key: str):
        scene = cases[key]
        device = scene["device"]
        planned = sum(a["duration_ms"] + a["hold_ms"] for a in scene["actions"])
        if scene["key"] == "load" or planned >= 30000:
            hint = f"，计划动作时长 {planned / 1000:g} 秒" if planned else ""
            print(f"  {device['width']}×{device['height']} 开始 {scene['key']}{hint}", flush=True)

    with tempfile.TemporaryDirectory(prefix="h5-replay-") as temp:
        site = Path(temp) / "site"
        require(not unpack(product.raw, site, product.files), name)
        trial = await run_trials(site, site_digest, plan, evidence, checkpoint=progress)
        await measure(source, trial, site, site_digest, plan)
        require(manifest(site) == product.files, f"{name} 复跑期间文件已改变")

    source.check()
    record = {
        "scope": "independent_replay",
        "checked_at": datetime.now(UTC).isoformat(),
        "build_id": str(key),
        "digest": product.build.digest,
        "original_report": str(source.report_id),
        "plan_id": str(product.build.plan_id),
        "visual_review_run": False,
        "environment": trial.environment,
        "blockers": trial.blockers,
        "results": trial.results,
    }
    data = encode(record).encode()
    atomic_write(evidence / "replay.json", data)
    verify_replay(
        evidence,
        item,
        record,
        cases,
        motion=plan.attraction is not None,
        baseline=str(plan.motion_base) if plan.motion_base else None,
    )
    return {
        "build_id": str(key),
        "filename": name,
        "cases": len(cases),
        "zip_sha256": product.build.digest,
        "replay_sha256": sha(data),
    }


def replay_delivery(index: Path, delivery: Path) -> int:
    downloads = read_downloads(index)
    require(delivery.is_dir(), f"交付目录不存在，{delivery}")
    settings = get_settings()
    parent = checked(settings.data_root, "qa")
    parent.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="replay-", dir=parent))
    print(f"复跑目录 {folder}", flush=True)
    passed, errors = [], []
    engine = build_engine(settings.sqlalchemy_url).execution_options(postgresql_readonly=True)
    try:
        sessions = session_factory(engine)
        for item in downloads:
            try:
                result = asyncio.run(replay_one(sessions, settings, delivery, folder, item))
            except (AppError, OSError, ValueError, KeyError, TypeError) as exc:
                errors.append(
                    {"build_id": item["build_id"], "filename": item["filename"], "error": str(exc)}
                )
                print(f"复跑失败，{item['filename']}，{exc}", file=sys.stderr, flush=True)
            else:
                passed.append(result)
                print(f"{item['filename']} 通过 {result['cases']} 项", flush=True)
    finally:
        engine.dispose()
    summary = {"products": passed, "errors": errors, "cases": sum(r["cases"] for r in passed)}
    atomic_write(folder / "summary.json", encode(summary).encode())
    print(f"{len(passed)} 个包通过，共 {summary['cases']} 项，{len(errors)} 个包需复核。")
    return int(bool(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description="在临时目录重新试玩交付包，不调用模型或写入业务表")
    parser.add_argument("index", type=Path, help="浏览器下载记录 downloads.json")
    parser.add_argument("--delivery", type=Path, default=BACKEND.parent / "交付")
    args = parser.parse_args()
    try:
        return replay_delivery(args.index, args.delivery.resolve())
    except SQLAlchemyError:
        print("复跑中止，无法读取本机数据库，请检查连接与迁移状态。", file=sys.stderr)
    except (AppError, OSError, ValueError) as exc:
        print(f"复跑中止，{exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
