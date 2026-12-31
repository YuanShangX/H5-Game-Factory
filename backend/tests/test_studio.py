"""Real Chromium against the production Vite bundle, Uvicorn and a private database schema."""

import asyncio
import os
import socket
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from app.config import Settings
from app.db.connection import BACKEND
from app.db.models import Task
from app.db.operations import record_operation
from app.db.tasks import _event, claim_step, set_paused, start_idea_batch
from app.main import create_app
from tests.test_operations import _reserve

pytestmark = pytest.mark.skipif(
    not (BACKEND.parent / "frontend/dist/index.html").exists(),
    reason="build frontend before browser tests",
)


@contextmanager
def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(160):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def screenshot(page, name, *, full_page=True):
    if output := os.getenv("H5_SCREENSHOTS"):
        page.screenshot(
            path=Path(output) / (name + ".png"), animations="disabled", full_page=full_page
        )


def test_browser_plan_revision(engine, sessions, ideas, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.harness.context import Harness
    from app.production import handlers
    from app.production.spec import Blueprint
    from app.workflow.checkpoints import checkpoints
    from app.workflow.graph import Workflow
    from app.workflow.worker import Worker
    from tests.test_planning import planning_task, specimen

    async def design(ctx, base):
        return Blueprint.model_validate(specimen())

    monkeypatch.setattr("app.production.planning.design", design)
    with sessions.begin() as db:
        key = planning_task(db, ideas[0])
    settings = Settings(_env_file=None, data_root=tmp_path)
    app = create_app(settings=settings, engine=engine)
    with (
        checkpoints(engine, schema=None) as saver,
        ThreadPoolExecutor(max_workers=1) as pool,
        serve(app) as url,
        sync_playwright() as p,
    ):
        w = Worker(Workflow(Harness(sessions, settings, handlers()), saver))
        assert pool.submit(asyncio.run, w.once()).result()
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1320, "height": 865})
        page.set_default_timeout(7500)
        page.goto(url + "/#/studio/" + str(key))
        panel = page.locator(".step-progress")
        expect(panel).to_contain_text("确认后 → 素材制作")
        panel.locator("summary").click()
        expect(panel.locator("li")).to_have_count(1)
        expect(panel.locator("li")).to_contain_text("已提交确认")
        page.get_by_role("button", name="方案", exact=True).click()
        expect(page.locator(".blueprint")).to_contain_text("验收用例 · 12")
        screenshot(page, "plan")
        page.get_by_role("button", name="编辑方案").click()
        page.get_by_label("画面风格").fill("靛蓝星空")
        page.get_by_role("button", name="保存新方案").click()
        expect(page.locator(".studio-head small")).to_contain_text("需求 2")
        expect(page.locator(".blueprint")).to_contain_text("手动修订已保存")
        expect(page.locator(".blueprint")).to_contain_text("靛蓝星空")
        expect(page.get_by_role("button", name="编辑方案")).to_have_count(0)
        expect(page.get_by_role("button", name="确认", exact=True)).to_have_count(0)
        assert pool.submit(asyncio.run, w.once()).result()
        expect(page.locator(".blueprint")).to_contain_text("方案快照")
        expect(page.locator(".blueprint")).to_contain_text("靛蓝星空")
        page.get_by_role("button", name="确认", exact=True).click()
        expect(page.locator(".studio-head .status")).to_have_text("排队中")
        page.get_by_role("button", name="进度", exact=True).click()
        expect(panel).to_contain_text("已确认，接下来 → 素材制作")
        assert pool.submit(asyncio.run, w.once()).result()
        expect(page.locator(".studio-head small")).to_contain_text("素材制作")
        expect(panel).to_contain_text("通过后 → 游戏开发")
        panel.locator("summary").click()
        expect(panel.locator("li").first).to_contain_text("确认生效")
        screenshot(page, "studio-history")
        panel.locator(".run-link").first.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("确认生效")
        expect(dialog.locator(".timeline")).to_contain_text("步骤完成")
        expect(dialog.locator(".timeline")).not_to_contain_text("等待确认")
        page.keyboard.press("Escape")
        panel.locator(".run-link").nth(1).click()
        expect(dialog.locator(".timeline")).to_contain_text("等待确认")
        expect(dialog).to_contain_text("需求 2")
        page.get_by_role("button", name="关闭", exact=True).click()
        expect(dialog).not_to_be_visible()
        browser.close()


def test_studio_task_lifecycle(engine, ideas, tmp_path):
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1360, "height": 830})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(7000)
        page.goto(url)
        expect(page.get_by_text("本地服务已连接")).to_be_visible()
        expect(page.locator(".stat strong").first).to_have_text("2")
        screenshot(page, "home")
        page.set_viewport_size({"width": 390, "height": 844})
        screenshot(page, "home-small")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="新建开发任务").click()
        page.get_by_role("button", name="流浪猫收容所").click()
        page.get_by_role("button", name="分阶段确认").click()
        page.get_by_role("button", name="启动 1 个任务").click()
        expect(page.get_by_text("实时连接")).to_be_visible()
        page.set_viewport_size({"width": 1360, "height": 830})
        page.get_by_role("button", name="暂停", exact=True).click()
        expect(page.locator(".step-progress")).to_contain_text("继续后恢复原进度")
        expect(page.get_by_role("button", name="继续")).to_be_visible()
        page.get_by_label("追加要求").fill("增加一个关卡")
        page.get_by_role("button", name="追加要求").click()
        expect(page.locator(".studio-head small")).to_contain_text("需求 2")
        page.get_by_role("button", name="继续").click()
        expect(page.locator(".studio-head .status")).to_have_text("排队中")
        screenshot(page, "studio")
        page.reload()
        expect(page.get_by_text("实时连接")).to_be_visible()
        # A different client updates the task. This page must catch up through EventSource.
        task_id = page.url.rsplit("/", 1)[1]
        for command, label in [("pause", "已暂停"), ("resume", "排队中")]:
            res = page.request.post(
                url + "/api/tasks/" + task_id + "/commands",
                data={"kind": command, "command_id": str(uuid4()), "req_no": 2},
            )
            assert res.ok
            expect(page.locator(".studio-head .status")).to_have_text(label)
        page.get_by_role("button", name="需求", exact=True).click()
        expect(page.get_by_text("增加一个关卡")).to_be_visible()
        page.on("dialog", lambda d: d.accept())
        page.get_by_role("button", name="取消任务").click()
        expect(page.locator(".studio-head .status")).to_have_text("已取消")
        page.get_by_role("button", name="进度", exact=True).click()
        expect(page.locator(".step-progress")).to_contain_text("本次任务已结束")
        assert not errors
        browser.close()


def test_attempt_event_pages_on_narrow_screen(engine, sessions, ideas, tmp_path):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        claim = claim_step(db, "worker")
        task = db.get(Task, key)
        for i in range(100):
            _event(db, task, "model.streaming", run_id=claim.run_id, summary=f"开始生成 {i}")
        _event(db, task, "operation.unknown", run_id=claim.run_id, reason="核对本次编辑结果")
        set_paused(db, key, uuid4(), 1, paused=True)
        _event(db, task, "budget.changed", summary="独立的批次操作")
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 320, "height": 700})
        page.goto(f"{url}/#/studio/{key}")
        page.locator(".step-progress summary").click()
        page.locator(".run-link").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("这次执行没有生效")
        expect(dialog.locator(".timeline details")).to_have_count(1)
        dialog.get_by_role("button", name="加载后续记录").click()
        expect(dialog).to_contain_text("核对本次编辑结果")
        expect(dialog).not_to_contain_text("独立的批次操作")
        expect(dialog.locator(".timeline details")).to_have_count(2)
        dialog.get_by_role("checkbox").check()
        feed = dialog.locator(".timeline details")
        expect(feed).to_have_count(102)
        assert feed.locator("summary p").all_text_contents()[1:-1] == [
            f"开始生成 {i}" for i in range(100)
        ]
        expect(dialog.get_by_role("button", name="加载后续记录")).to_have_count(0)
        assert dialog.evaluate("el=>el.scrollWidth<=el.clientWidth")
        browser.close()


def test_studio_event_bursts_and_history(engine, sessions, ideas, tmp_path):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])

    def append_through(last):
        with sessions.begin() as db:
            task = db.get(Task, key)
            for seq in range(task.event_seq + 1, last + 1):
                _event(db, task, "model.streaming", summary=f"进度 {seq}")

    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"{url}/#/studio/{key}")
        expect(page.get_by_text("实时连接")).to_be_visible()
        feed = page.locator(".timeline details")
        earlier = page.get_by_role("button", name="加载更早的记录")

        def check_range(first, last):
            rows = [f"进度 {i}" for i in range(last, max(first - 1, 1), -1)]
            expect(feed).to_have_count(last - first + 1, timeout=10000)
            assert feed.locator("summary p").all_text_contents()[: len(rows)] == rows
            if first == 1:
                expect(feed.last).to_contain_text("创建任务")
                expect(earlier).to_have_count(0)

        check_range(1, 1)
        append_through(161)  # One commit, larger than the detail snapshot.
        check_range(1, 161)
        append_through(468)  # Larger than a full SSE page and the in-memory window.
        check_range(169, 468)
        earlier.click()
        check_range(69, 468)
        earlier.click()
        check_range(1, 468)
        append_through(489)
        check_range(1, 489)
        page.reload()
        check_range(390, 489)
        earlier.click()
        check_range(290, 489)
        browser.close()


def test_studio_displays_millionths(engine, sessions, ideas, tmp_path):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1], currency="CNY", budget=Decimal("5"))
        claim = claim_step(db, "test")
        op = _reserve(db, claim, "1.5")
        record_operation(db, op.operation_id, status="succeeded", actual_cost=Decimal("1.000001"))
        _reserve(db, claim, "0.000009", key="assets:pending")
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 320, "height": 640})
        page.goto(f"{url}/#/studio/{key}")
        expect(page.locator(".preview .foot")).to_contain_text("累计 1.000001 CNY")
        expect(page.locator(".preview .foot")).to_contain_text("预留 0.000009")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


def test_catalog_interactive_import(engine, tmp_path):
    from app.db.__main__ import DEFAULT_CATALOG

    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 840})
        page.set_default_timeout(10000)
        page.goto(url + "/#/ideas")
        page.get_by_role("button", name="导入文件").click()
        page.get_by_label("上传创意").set_input_files(DEFAULT_CATALOG)
        page.get_by_role("button", name="确认导入").click()
        expect(page.get_by_role("status")).to_contain_text("新增 715 条创意")
        page.get_by_label("搜索创意").fill("黑洞吞噬")
        expect(page.locator(".idea")).to_have_count(1)
        screenshot(page, "catalog")
        page.locator(".idea-body").click()
        expect(page.get_by_role("dialog")).to_contain_text("第 499 条")
        page.get_by_label("修改标签").fill("物理，3D")
        page.get_by_role("button", name="保存标签").click()
        expect(page.get_by_role("dialog").get_by_role("status")).to_have_text("已保存")
        page.keyboard.press("Escape")
        page.get_by_role("button", name="选择黑洞吞噬").click()
        page.get_by_role("button", name="批量开发").click()
        expect(page.get_by_role("button", name="启动 1 个任务")).to_be_enabled()
        browser.close()
