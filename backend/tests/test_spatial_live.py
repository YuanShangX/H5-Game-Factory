"""B04/B05. Rebuild real versions in an isolated schema. No external requests."""

import asyncio
import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.config import Settings, get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import Build, Event, Game, Run, Task
from app.db.publication import publish_preview
from app.db.tasks import start_idea_batch
from app.harness.context import Harness, Obsolete
from app.harness.tools import Editor
from app.main import create_app
from app.production import handlers
from app.production.planning import freeze, plan
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.transitions import record_discard, stage_result
from app.workflow.worker import Worker
from tests.test_decisions import source_id
from tests.test_fault_repair import production_clone
from tests.test_studio import screenshot, serve
from tests.test_workflow import command


@pytest.mark.skipif(not os.getenv("H5_SPATIAL_PREVIEW"), reason="opt-in real 3D versions")
def test_delayed_write_and_rollback_real_city(engine, sessions, monkeypatch):
    settings = get_settings()
    origin = UUID(os.environ["H5_SPATIAL_PREVIEW"])
    root = settings.data_root / "qa" / uuid4().hex[:12]
    live = build_engine(settings.sqlalchemy_url)
    try:
        with session_factory(live)() as db:
            active = db.get(Build, origin)
            assert active.kind == "preview" and active.version_no > 3
            actual = list(
                db.scalars(
                    select(Build)
                    .where(
                        Build.game_id == active.game_id,
                        (Build.version_no <= 3) | (Build.id == origin),
                    )
                    .order_by(Build.version_no)
                )
            )
            assert len(actual) == 4
    finally:
        live.dispose()
    with sessions.begin() as db:
        versions = [production_clone(db, root, settings, item.id) for item in actual]
        (tid,) = start_idea_batch(db, uuid4(), [source_id(db, 499)])
        task = db.get(Task, tid)
        task.admitted_at = datetime.now(UTC)
        task.stage = "plan"
        task.phase = "polish"
        game = task.game_id
    settings = Settings(_env_file=None, data_root=root)
    print("3D acceptance", root, flush=True)

    async def replay_design(ctx):
        if ctx.resume.get("rollback"):
            return await plan(ctx)
        return freeze(ctx, versions[min(3, ctx.claim.req_no - 1)][0])

    async def replay_source(self, messages):
        files = versions[min(3, self.ctx.claim.req_no - 1)][1]
        for file in sorted(files.rglob("*")):
            if file.is_file():
                self.project.write(
                    "src/" + file.relative_to(files).as_posix(), file.read_bytes().decode()
                )
        return self.finish("重建真实源码，核对可玩版本")

    monkeypatch.setattr(Editor, "run", replay_source)
    harness = Harness(sessions, settings, {**handlers(), "plan": replay_design})
    with checkpoints(engine, schema=None) as saver:
        w = Worker(Workflow(harness, saver), lease_seconds=300)

        def advance(stage):
            assert asyncio.run(w.once())
            with sessions() as db:
                task = db.get(Task, tid)
                assert task.stage == stage and task.status == "queued", (task.stage, task.reason)
                return db.get(Build, task.candidate_build_id) if task.candidate_build_id else None

        ready = []
        for i in range(3):
            if i:
                assert (
                    command(
                        sessions,
                        tid,
                        "change",
                        req_no=i,
                        text="加载下一版的真实已存档源码",
                        viewed_build_id=ready[-1].id,
                    )["status"]
                    == "applied"
                )
            advance("assets")
            advance("develop")
            version = advance("test")
            assert version.digest == actual[i].digest
            ready.append(version)
        third = ready[-1]
        assert third.version_no == 3
        assert (
            command(
                sessions, tid, "change", req_no=3, text="增加吞噬粒子", viewed_build_id=third.id
            )["status"]
            == "applied"
        )
        advance("assets")
        advance("develop")
        # Complete a real isolated build but hold its result before the transition.
        slow = w.claim()
        outdated = asyncio.run(harness.run_step(slow))
        assert outdated.outcome == "ready" and outdated.data["digest"] == active.digest
        assert (
            command(
                sessions,
                tid,
                "change",
                req_no=4,
                text="采用复核后的正式修改",
                viewed_build_id=third.id,
            )["status"]
            == "applied"
        )
        advance("assets")
        advance("develop")
        latest = advance("test")
        assert latest.digest == active.digest and latest.id != UUID(outdated.data["build_id"])
        with pytest.raises(Obsolete):
            stage_result(sessions, slow, outdated)
        assert record_discard(sessions, slow) and not record_discard(sessions, slow)
        with sessions.begin() as db:
            assert not publish_preview(db, slow, UUID(outdated.data["build_id"]))
            assert db.get(Game, game).playable_build_id == latest.id
            assert db.get(Run, slow.run_id).status == "obsolete"
            event = db.scalars(
                select(Event).where(Event.run_id == slow.run_id, Event.kind == "step.discarded")
            ).one()
            assert event.payload["previous_req_no"] == 4
            task = db.get(Task, tid)
            unchanged = (task.req_no, task.step_no, task.event_seq)
        with serve(create_app(settings=settings, engine=engine)) as url, sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 950})
            page.set_default_timeout(12500)
            page.goto(url + "/#/studio/" + str(tid))
            picker = page.get_by_label("试玩版本")
            for version in [latest, third, latest, third]:
                picker.select_option(str(version.id))
                expect(picker).to_have_value(str(version.id))
                expect(page.frame_locator("iframe").locator("#game")).to_be_visible()
                expect(page.frame_locator("iframe").locator("#mass")).to_have_text("2")
            with sessions() as db:
                t = db.get(Task, tid)
                assert (t.req_no, t.step_no, t.event_seq) == unchanged
                assert db.get(Game, game).playable_build_id == latest.id
            page.get_by_role("button", name="以此版回退").click()
            expect(page.locator(".studio-head small")).to_contain_text("需求 6")
            page.get_by_label("对比版本").click()
            expect(page.locator("iframe")).to_have_count(2)
            page.get_by_label("对照版本").select_option(str(latest.id))
            expect(page.frame_locator("iframe").first.locator("#game")).to_be_visible()
            expect(page.frame_locator("iframe").last.locator("#game")).to_be_visible()
            screenshot(page, "B-rollback-compare")
            browser.close()
        advance("assets")
        advance("develop")
        restored = advance("test")
        assert (
            restored.id != third.id
            and restored.path != third.path
            and restored.run_id != third.run_id
        )
        assert restored.git_commit == third.git_commit and restored.digest == third.digest
        with sessions() as db:
            assert db.get(Game, game).playable_build_id == restored.id
            assert db.get(Game, game).accepted_build_id is None
            assert db.get(Build, latest.id).digest == active.digest
        with serve(create_app(settings=settings, engine=engine)) as url, sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1400, "height": 930})
            page.goto(url + "/#/studio/" + str(tid))
            picker = page.get_by_label("试玩版本")
            expect(picker).to_have_value(str(restored.id))
            for version in [restored, latest, third]:
                picker.select_option(str(version.id))
                expect(picker).to_have_value(str(version.id))
                frame = page.frame_locator("iframe")
                expect(frame.locator("#game")).to_be_visible()
                frame.locator("#camera").click()
                expect(frame.locator("#cameraView")).to_have_text("东南侧")
            browser.close()
    summary = {
        "origin": str(origin),
        "game": str(game),
        "task": str(tid),
        "old_run": str(slow.run_id),
        "discard_seq": event.seq,
        "versions": [
            {
                "id": str(b.id),
                "version": b.version_no,
                "sha256": b.digest,
                "commit": b.git_commit,
                "run": str(b.run_id),
            }
            for b in [third, latest, restored]
        ],
    }
    (root / "acceptance.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    print(summary, flush=True)
