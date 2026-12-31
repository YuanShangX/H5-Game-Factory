"""Opt-in acceptance A08/A09 on isolated copies of a real generated game and real model repairs."""

import asyncio
import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import Asset, Build, BuildAsset, Plan, Task
from app.db.models import TestResult as Result
from app.db.models import TestRun as Report
from app.db.tasks import start_idea_batch
from app.harness.context import Harness
from app.harness.tools import Editor
from app.production import handlers
from app.production.assets import original, store_bytes
from app.production.planning import freeze
from app.production.spec import Blueprint
from app.runtime import active_settings
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_decisions import source_id


def production_clone(db, root, settings, source_id):
    manager = build_engine(settings.sqlalchemy_url)
    try:
        with session_factory(manager)() as live:
            source = live.get(Build, source_id)
            assert source and source.kind == "preview" and source.boot_ok
            spec = live.get(Plan, source.plan_id).body
            files = (
                settings.data_root
                / f"games/{source.game_id}/work/{source.task_id}/{source.run_id}/src"
            )
            refs = {}
            for pair, original_asset in live.execute(
                select(BuildAsset, Asset).join(Asset).where(BuildAsset.build_id == source_id)
            ):
                file = original(settings.data_root, original_asset)
                path, digest = store_bytes(root, file.read_bytes(), file.suffix[1:])
                row = Asset(
                    id=uuid4(),
                    digest=digest,
                    path=path,
                    source=original_asset.source,
                    usage_terms=original_asset.usage_terms,
                    permitted=True,
                )
                db.add(row)
                refs[pair.package_path.split("/")[-1].split(".")[0]] = str(row.id)
            data = {k: spec[k] for k in Blueprint.model_fields if k in spec}
            for item in data["assets"]:
                if item["key"] in refs:
                    item.update(method="reuse", reference=refs[item["key"]])
            return Blueprint.model_validate(data), files
    finally:
        manager.dispose()


@pytest.mark.skipif(
    not os.getenv("H5_FAULT_PREVIEW") or os.getenv("H5_LIVE_MODEL") != "1",
    reason="opt-in live fault injection",
)
def test_actual_corruption_and_model_repair(sessions, engine, monkeypatch):
    settings = active_settings(get_settings())
    root = settings.data_root / "qa" / uuid4().hex[:12]
    source = UUID(os.environ["H5_FAULT_PREVIEW"])
    with sessions.begin() as db:
        spec, files = production_clone(db, root, settings, source)
        (key,) = start_idea_batch(db, uuid4(), [source_id(db)])
        task = db.get(Task, key)
        task.admitted_at = datetime.now(UTC)
        task.stage = "plan"
        game = task.game_id
    print("qa", root, key, game, flush=True)
    settings = settings.model_copy(update={"data_root": root})

    async def seeded(ctx):
        return freeze(ctx, spec)

    async def inject(self, messages):
        for file in sorted(files.rglob("*")):
            if not file.is_file():
                continue
            text = file.read_text(encoding="utf8")
            if file.name == "state.ts":
                assert text.count("score++;play(1)") == 1
                text = text.replace("score++;play(1)", "score+=2;play(1)")
            if file.name == "style.css":
                text += "\n@media(max-width:340px){#result:not([hidden]) ~ #calm, #stage:has(#result:not([hidden])) #calm{top:300px!important;left:60px!important;width:200px!important;height:68px!important;z-index:9999!important}#calm *{pointer-events:none}}"
            self.project.write("src/" + file.relative_to(files).as_posix(), text)
        return self.finish("测试专用故障注入")

    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(Harness(sessions, settings, {**handlers(), "plan": seeded}), saver)
        )
        with monkeypatch.context() as patch:
            patch.setattr(Editor, "run", inject)
            for _ in range(4):
                ran = asyncio.run(worker.once())
                with sessions() as db:
                    state = db.get(Task, key)
                    print(state.stage, state.status, state.reason, flush=True)
                    assert ran and state.status == "queued", state.reason
        with sessions() as db:
            task = db.get(Task, key)
            bad = db.scalar(select(Report))
            assert bad, task.reason
            print("faults", bad.id, bad.build_id, bad.blockers[:6], flush=True)
            actual = db.get(Result, (bad.id, "play")).actual
            assert (
                actual["after"]["rescued"]["text"] == "2"
                and actual["before"]["rescued"]["text"] == "0"
            )
            actual = db.get(Result, (bad.id, "finish__compact")).actual
            assert actual["after"]["restart"]["hit"] == "calm", actual["after"]["restart"]
            assert task.stage == "develop" and task.status == "queued", task.reason
        # The injection fixture has been removed. Repair uses normal tools, code, model and replay.
        for _ in range(2):
            assert asyncio.run(worker.once())
        with sessions() as db:
            task = db.get(Task, key)
            reports = list(db.scalars(select(Report).order_by(Report.sealed_at)))
            assert len(reports) == 2, (task.stage, task.reason)
            fixed = reports[-1]
            print("after repair", fixed.id, fixed.build_id, fixed.blockers, flush=True)
            result = db.get(Result, (fixed.id, "play")).actual
            assert (
                result["before"]["rescued"]["text"] == "0"
                and result["after"]["rescued"]["text"] == "1"
            )
            assert db.get(Result, (fixed.id, "restart__compact")).outcome == "pass"
            assert (
                task.stage == "judge" and fixed.build_id != bad.build_id and not fixed.blockers
            ), task.reason
            (root / "acceptance.json").write_text(
                json.dumps(
                    {
                        "task": str(key),
                        "game": str(game),
                        "origin": str(source),
                        "before": str(bad.id),
                        "after": str(fixed.id),
                    },
                    indent=2,
                ),
                encoding="utf8",
            )
