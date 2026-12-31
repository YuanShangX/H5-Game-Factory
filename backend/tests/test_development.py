"""Real preview, command, diff and rollback integration using a test-only editing fixture."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.config import Settings
from app.db.models import Build, Game, Requirement, Task
from app.db.tasks import start_idea_batch
from app.harness.context import Harness
from app.harness.tools import Editor
from app.main import create_app
from app.production import handlers
from app.production.spec import Blueprint
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_planning import specimen
from tests.test_studio import screenshot, serve
from tests.test_workflow import command


def _versions(sessions, engine, tmp_path, ideas, monkeypatch):
    async def design(ctx, base):
        return Blueprint.model_validate(specimen())

    async def editor(self, messages):
        rev = self.ctx.claim.req_no
        self.project.write(
            "src/main.ts",
            f"""const stage=document.getElementById('app');stage.innerHTML='<canvas id="game"></canvas><b id="rev">{rev}</b>';""",
        )
        return self.finish(str(rev))

    monkeypatch.setattr("app.production.planning.design", design)
    monkeypatch.setattr(Editor, "run", editor)
    settings = Settings(_env_file=None, data_root=tmp_path)
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        task = db.get(Task, key)
        task.stage = "plan"
        task.admitted_at = datetime.now(UTC)
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(Workflow(Harness(sessions, settings, handlers()), saver))
        versions = []
        for req in range(1, 4):
            if req == 2:
                assert (
                    command(sessions, key, "change", text="改画面", viewed_build_id=versions[0].id)[
                        "status"
                    ]
                    == "applied"
                )
            if req == 3:
                assert (
                    command(sessions, key, "rollback", req_no=2, viewed_build_id=versions[0].id)[
                        "status"
                    ]
                    == "applied"
                )
            for _ in range(3):
                assert asyncio.run(worker.once())
            with sessions() as db:
                task = db.get(Task, key)
                assert task.stage == "test" and task.status == "queued", task.reason
                assert task.resume_data["asset_run_id"]
                versions.append(db.get(Build, task.candidate_build_id))
        first, second, last = versions
        assert first.digest == last.digest != second.digest
        assert first.git_commit == last.git_commit != second.git_commit
        assert [v.version_no for v in versions] == [1, 2, 3]
    return settings, key, versions


def test_preview_diff_revision_and_rollback(sessions, engine, tmp_path, ideas, monkeypatch):
    settings, key, (_, second, last) = _versions(sessions, engine, tmp_path, ideas, monkeypatch)
    with TestClient(create_app(settings=settings, engine=engine)) as api:
        assert api.get(f"/api/tasks/{uuid4()}/builds/{last.id}/preview").status_code == 404
        response = api.get(f"/api/tasks/{key}/builds/{last.id}/details?before={second.id}")
        assert response.status_code == 200 and "src/main.ts" in response.json()["diff"]
    with serve(create_app(settings=settings, engine=engine)) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 920})
        page.set_default_timeout(9000)
        page.goto(url + "/#/studio/" + str(key))
        expect(page.frame_locator("iframe").locator("#rev")).to_have_text("1")
        page.get_by_label("试玩版本").select_option(str(second.id))
        expect(page.frame_locator("iframe").locator("#rev")).to_have_text("2")
        page.get_by_label("对比版本").click()
        expect(page.locator("iframe")).to_have_count(2)
        expect(page.frame_locator("iframe").first.locator("#rev")).to_have_text("1")
        origins = {frame.evaluate("location.origin") for frame in page.frames}
        assert len(origins) == 3
        page.get_by_label("源码差异与引用").click()
        expect(page.locator(".code-diff")).to_contain_text("src/main.ts")
        browser.close()
    with sessions() as db:
        assert db.scalar(select(Game.playable_build_id)) == last.id


def test_continue_older_build_across_reload_and_next_preview(
    sessions, engine, tmp_path, ideas, monkeypatch
):
    settings, key, (first, second, last) = _versions(sessions, engine, tmp_path, ideas, monkeypatch)
    assert command(sessions, key, "cancel", req_no=3)["status"] == "applied"
    with (
        checkpoints(engine, schema=None) as saver,
        ThreadPoolExecutor(max_workers=1) as pool,
        serve(create_app(settings=settings, engine=engine)) as url,
        sync_playwright() as p,
    ):
        worker = Worker(Workflow(Harness(sessions, settings, handlers()), saver))
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 940})
        page.goto(f"{url}/#/studio/{key}")
        picker = page.get_by_label("试玩版本")
        expect(picker).to_have_value(str(last.id))
        picker.select_option(str(second.id))
        page.get_by_role("button", name="继续开发").click()
        page.get_by_label("修改要求").fill("从第二版继续")
        page.get_by_role("button", name="创建精修任务").click()
        expect(page.locator(".studio-head small")).to_contain_text("需求 1")
        child = UUID(page.url.rsplit("/", 1)[1])
        expect(picker).to_have_value(str(second.id))
        other = browser.new_page(viewport={"width": 320, "height": 700})
        other.goto(page.url)
        other_picker = other.get_by_label("试玩版本")
        expect(other_picker).to_have_value(str(second.id))
        other.reload()
        expect(other.frame_locator("iframe").locator("#rev")).to_have_text("2")
        other_picker.select_option(str(first.id))
        with sessions() as db:
            assert db.get(Requirement, (child, 1)).base_build_id == second.id
            assert db.get(Game, last.game_id).playable_build_id == last.id
        for _ in range(3):
            assert pool.submit(asyncio.run, worker.once()).result()
        with sessions() as db:
            created = db.get(Task, child).candidate_build_id
            assert created and created != last.id
            assert db.get(Game, last.game_id).playable_build_id == created
        expect(picker).to_have_value(str(created))
        expect(other.locator(".studio-head small")).to_contain_text("试玩测试")
        expect(other_picker).to_have_value(str(first.id))
        expect(other.get_by_role("button", name="跟随任务")).to_be_visible()
        assert other.evaluate("document.documentElement.scrollWidth<=innerWidth")
        screenshot(other, "pinned-version-phone")
        other.get_by_role("button", name="跟随任务").click()
        expect(other_picker).to_have_value(str(created))
        other.goto(f"{url}/#/studio/{key}")
        expect(other_picker).to_have_value(str(last.id))
        browser.close()
