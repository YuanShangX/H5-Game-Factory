"""Exercise the real local API, Vite bundle and Chromium on wide and small screens."""

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.config import Settings
from app.db.connection import BACKEND
from app.db.models import Operation, Task
from app.main import create_app
from tests.test_receipts import submitted
from tests.test_studio import screenshot, serve

pytestmark = pytest.mark.skipif(
    not (BACKEND.parent / "frontend/dist/index.html").exists(),
    reason="build frontend before browser tests",
)


def fits(page):
    for width in (1360, 768, 390, 320):
        page.set_viewport_size({"width": width, "height": 860})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    page.set_viewport_size({"width": 1360, "height": 860})


def test_batch_settings_adjust_and_commands(engine, ideas, tmp_path):
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1360, "height": 860})
        page.set_default_timeout(9000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(url + "/#/settings")
        page.get_by_label("文本模型").fill("test-chat")
        page.get_by_label("并行任务数").fill("3")
        page.get_by_label("默认预算上限").fill("14500")
        page.get_by_label("每百万输入单价").fill("12.55")
        page.get_by_label("每百万输出单价").fill("56.22")
        page.get_by_label("计价币种").fill("CNY")
        page.get_by_role("button", name="保存设置").click()
        expect(page.get_by_role("status")).to_contain_text("设置已保存")
        page.reload()
        expect(page.get_by_label("并行任务数")).to_have_value("3")
        expect(page.get_by_label("文本模型")).to_have_value("test-chat")
        screenshot(page, "C-settings")
        fits(page)
        page.get_by_role("button", name="新建任务").click()
        page.get_by_role("button", name="流浪猫收容所").click()
        page.get_by_role("button", name="黑洞吞噬").click()
        expect(page.get_by_label("预算上限", exact=True)).to_have_value("14500")
        unit = page.get_by_role("dialog").get_by_label("计费单位")
        unit.select_option("CNY")
        expect(page.get_by_label("预算上限", exact=True)).to_have_value("")
        unit.select_option("TOK")
        page.get_by_label("立项名额").fill("1")
        page.get_by_role("button", name="启动 2 个任务").click()
        expect(page.locator(".managed-task")).to_have_count(2)
        expect(page.locator(".batch-info")).to_contain_text("14,500")
        row = page.locator(".managed-task").filter(has_text="流浪猫收容所")
        row.get_by_role("button", name="暂停").click()
        expect(row.locator(".status")).to_have_text("已暂停")
        page.reload()
        expect(row.locator(".status")).to_have_text("已暂停")
        page.get_by_role("button", name="调整预算").click()
        page.get_by_label("新上限").fill("26999.99")
        page.get_by_label("调整原因").fill("增加素材额度")
        page.get_by_role("button", name="保存预算").click()
        expect(page.locator(".batch-numbers")).to_contain_text("26,999.99")
        page.get_by_text("预算调整记录").click()
        expect(page.locator(".adjustments")).to_contain_text("增加素材额度")
        screenshot(page, "C-batch")
        fits(page)
        page.set_viewport_size({"width": 390, "height": 844})
        screenshot(page, "C-batch-phone")
        row.get_by_role("button", name="继续").click()
        expect(row.locator(".status")).to_have_text("排队中")
        page.on("dialog", lambda d: d.accept())
        row.get_by_role("button", name="取消任务").click()
        expect(row.locator(".status")).to_have_text("已取消")
        page.get_by_role("link", name="全部批次").click()
        expect(page.locator(".batch-row")).to_have_count(1)
        fits(page)
        page.get_by_role("button", name="所有任务").click()
        expect(page.locator(".managed-task")).to_have_count(2)
        fits(page)
        assert not errors
        browser.close()


def test_receipt_review_ui(engine, sessions, tmp_path, ideas):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1320, "height": 840})
        page.set_default_timeout(9500)
        page.goto(url + "/#/home")
        expect(page.locator(".receipt-notice")).to_contain_text("1 笔操作待核对")
        page.get_by_role("link", name="核对回执").click()
        expect(page.locator(".batch-row")).to_have_count(1)
        expect(page.locator(".batch-cost")).to_contain_text("1 笔待核对")
        fits(page)
        page.locator(".batch-row").click()
        page.wait_for_url("**/#/tasks/" + str(ctx.batch.id))
        page.get_by_role("button", name="查询回执").click()
        expect(page.get_by_role("status")).to_contain_text("保留预留额度")
        expect(page.locator(".receipt-id")).to_contain_text(str(ticket.id))
        fits(page)
        screenshot(page, "C-receipt")
        page.set_viewport_size({"width": 375, "height": 730})
        page.get_by_role("button", name="凭证入账").click()
        page.get_by_label("供应商回执编号").fill("qa-invoice-1342")
        page.get_by_label("核实结果").select_option("billed_without_result")
        page.get_by_label("实际费用").fill("95")
        page.get_by_label("核对依据").fill("测试用账单中的第 1 行")
        save = page.get_by_role("button", name="确认入账")
        expect(save).to_be_disabled()
        page.get_by_role("checkbox").check()
        save.click()
        expect(page.get_by_role("status")).to_contain_text("已按凭证结算")
        expect(page.locator(".receipt-row")).to_have_count(0)
        expect(page.locator(".batch-numbers")).to_contain_text("95")
        page.goto(url + "/#/tasks/receipts")
        expect(page.locator(".batch-list")).to_contain_text("暂无待核对的操作")
        page.get_by_role("link", name="显示全部批次").click()
        expect(page.locator(".batch-row")).to_have_count(1)
        browser.close()
    with sessions() as db:
        assert db.scalar(select(Operation.actual_cost)) == 95
        assert db.get(Task, ctx.claim.task_id).status == "needs_review"
