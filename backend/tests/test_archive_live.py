"""A11–12 on isolated copies of a real polished game. Explicit opt-in, two paid visual reviews."""

import asyncio
import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db.models import Build, Game, Release, Task
from app.db.models import TestRun as Report
from app.db.publication import accept_release
from app.db.tasks import start_idea_batch
from app.harness import archive
from app.harness.context import Harness
from app.harness.tools import Editor
from app.production import handlers
from app.production.planning import freeze
from app.production.releases import cached_site, load_product
from app.runtime import active_settings
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_decisions import source_id
from tests.test_fault_repair import production_clone


@pytest.mark.skipif(
    not os.getenv("H5_ZIP_PREVIEW") or os.getenv("H5_LIVE_MODEL") != "1",
    reason="opt-in real ZIP fault injection",
)
def test_actual_missing_image_repackage_and_reject_stale_report(sessions, engine, monkeypatch):
    settings = active_settings(get_settings())
    root = settings.data_root / "qa" / uuid4().hex[:12]
    origin = UUID(os.environ["H5_ZIP_PREVIEW"])
    with sessions.begin() as db:
        spec, files = production_clone(db, root, settings, origin)
        (tid,) = start_idea_batch(db, uuid4(), [source_id(db)])
        task = db.get(Task, tid)
        task.admitted_at = datetime.now(UTC)
        task.stage = "plan"
        task.phase = "polish"
        game = task.game_id
    print("evidence", root, tid, game, flush=True)
    settings = settings.model_copy(update={"data_root": root})

    async def seed_plan(ctx):
        return freeze(ctx, spec)

    async def seed_game(self, messages):
        for file in sorted(files.rglob("*")):
            if file.is_file():
                self.project.write(
                    "src/" + file.relative_to(files).as_posix(), file.read_text(encoding="utf-8")
                )
        return self.finish("直接复用待验收的真实游戏工程")

    pack = archive.pack

    def omit_image(folder, hashes):
        assert "assets/stray_cat.png" in hashes
        return pack(
            folder,
            {name: digest for name, digest in hashes.items() if name != "assets/stray_cat.png"},
        )

    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(Harness(sessions, settings, {**handlers(), "plan": seed_plan}), saver)
        )

        def advance(to):
            assert asyncio.run(worker.once())
            with sessions() as db:
                task = db.get(Task, tid)
                print(task.stage, task.status, task.reason, task.candidate_build_id, flush=True)
                assert task.stage == to and task.status == "queued", task.reason
                return task.candidate_build_id

        with monkeypatch.context() as p:
            p.setattr(Editor, "run", seed_game)
            advance("assets")
            advance("develop")
            preview = advance("test")
        advance("package")
        with monkeypatch.context() as p:
            p.setattr(archive, "pack", omit_image)
            bad = advance("verify")
        assert advance("package") == preview
        with sessions() as db:
            rejected = db.scalars(select(Report).where(Report.build_id == bad)).one()
            assert rejected.blockers and "assets/stray_cat.png" in str(rejected.blockers)
            assert "404" in str(rejected.environment["archive"]["startup"]["errors"])
            assert not db.get(Release, bad) and db.get(Game, game).playable_build_id == preview
            print("missing asset", rejected.id, rejected.blockers, flush=True)
        fresh = advance("verify")
        assert fresh != bad
        claim = worker.claim()
        with sessions.begin() as db:
            assert not accept_release(db, claim, fresh, rejected.id)
            assert db.get(Task, tid).status == "running" and not db.get(Release, fresh)
            assert db.get(Build, bad).digest != db.get(Build, fresh).digest
        asyncio.run(worker.process(claim))
        with sessions() as db:
            task = db.get(Task, tid)
            assert task.status == "delivered", (task.stage, task.status, task.reason)
            release = db.get(Release, fresh)
            passed = db.get(Report, release.test_run_id)
            assert not passed.blockers and passed.id != rejected.id and passed.build_id == fresh
            assert passed.observed_digest == db.get(Build, fresh).digest
            assert db.get(Game, game).accepted_build_id == fresh
        product = load_product(sessions, root, fresh)
        assert (cached_site(root, product) / "index.html").is_file()
        result = {
            k: str(v)
            for k, v in dict(
                origin=origin,
                game=game,
                task=tid,
                preview=preview,
                bad=bad,
                bad_report=rejected.id,
                accepted=fresh,
                accepted_report=passed.id,
                sha256=product.build.digest,
            ).items()
        }
        (root / "acceptance.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(result, flush=True)
