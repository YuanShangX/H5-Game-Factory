"""Exercise the bundled form, HTTP boundary, FastAPI and PostgreSQL without a paid provider."""

from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright

from app.db.connection import BACKEND
from app.db.models import Task
from app.db.tasks import claim_step, start_idea_batch
from app.errors import AppError
from app.main import create_app
from app.runtime import active_settings, bind_task
from app.task_settings import for_task
from app.workflow.transitions import fail_step
from tests.provider_server import FIRST, IMAGE, SECOND, provider_server
from tests.test_providers import URL, config, edit
from tests.test_studio import screenshot, serve

pytestmark = pytest.mark.skipif(
    not (BACKEND.parent / "frontend/dist/index.html").exists(),
    reason="build frontend before browser tests",
)


def fits(page):
    for width in (1600, 1360, 1144, 1080, 920, 850, 780, 730, 440, 390, 320):
        page.set_viewport_size({"width": width, "height": 830})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert page.locator(".runtime-fields").evaluate_all(
            "sections => sections.every(el=>el.scrollWidth<=el.clientWidth+1)"
        ), width
    page.set_viewport_size({"width": 1400, "height": 930})


def test_settings_ui_real_probes_quick_switch_and_no_browser_storage(engine, tmp_path):
    with provider_server() as service:
        settings = config(tmp_path, service.base)
        app = create_app(settings=settings, engine=engine)
        with serve(app) as origin, sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1400, "height": 930})
            page.set_default_timeout(10000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(origin + "/#/settings")
            llm = page.get_by_role("region", name="LLM 配置")
            image = page.get_by_role("region", name="Image 配置")
            text = llm.get_by_label("文本模型", exact=True)
            key = llm.get_by_label("API Key", exact=True)
            address = llm.get_by_label("Base URL")
            save = page.get_by_role("button", name="保存设置")
            flash = page.locator(".runtime-head")
            expect(text).to_have_value("text-alpha")
            expect(key).to_have_value("")
            assert "8123" in key.get_attribute("placeholder")
            assert not service.requests
            fits(page)
            screenshot(page, "providers-initial")
            llm.get_by_role("button", name="获取模型列表").click()
            expect(llm.get_by_role("status")).to_contain_text("已获取 3 个模型")
            llm.get_by_role("button", name="展开文本模型列表").click()
            screenshot(page, "providers-picker")
            llm.get_by_role("option", name="text-alpha").click()
            vision = llm.get_by_label("视觉模型", exact=True)
            vision.fill("bet")
            vision.press("ArrowDown")
            vision.press("Enter")
            expect(vision).to_have_value("vision-beta")
            llm.get_by_role("button", name="测试连接").click()
            expect(page.get_by_role("dialog")).to_contain_text("可能产生费用")
            page.get_by_role("button", name="取消").click()
            assert len(service.requests) == 1
            for label, note in [("测试连接", "完整的流式"), ("测试视觉", "正确识别")]:
                llm.get_by_role("button", name=label).click()
                page.get_by_role("button", name="确认测试").click()
                expect(llm.get_by_role("status")).to_contain_text(note, timeout=12000)

            image.get_by_label("Base URL").fill(service.base + "/paint/v1")
            image.get_by_label("API Key", exact=True).fill(IMAGE)
            image.get_by_role("button", name="获取模型列表").click()
            expect(image.get_by_role("status")).to_contain_text("3 个模型")
            image.get_by_label("图片模型", exact=True).click()
            image.get_by_role("option", name="paint-one").click()
            image.get_by_label("每张费用").fill("0.18")
            image.get_by_label("使用许可").fill("仅限测试")
            image.get_by_role("button", name="测试出图").click()
            dialog = page.get_by_role("dialog")
            expect(dialog).to_contain_text("1024")
            dialog.get_by_role("button", name="确认测试").click()
            expect(image.get_by_role("status")).to_contain_text("已生成并解码")
            save.click()
            expect(flash).to_contain_text("设置已保存")
            assert active_settings(settings).image_configured
            expect(image.get_by_label("API Key", exact=True)).to_have_value("")
            assert [(r[0], r[1]) for r in service.requests] == [
                ("/one/v1/models", FIRST),
                ("/one/v1/chat/completions", FIRST),
                ("/one/v1/chat/completions", FIRST),
                ("/paint/v1/models", IMAGE),
                ("/paint/v1/images/generations", IMAGE),
            ]
            screenshot(page, "providers-saved")
            llm.get_by_role("button", name="新增 LLM 供应商").click()
            expect(key).to_have_value("")
            expect(address).to_have_value("")
            llm.get_by_label("供应商名称").fill("备用服务")
            address.fill(service.base + "/error/v1")
            key.fill(SECOND)
            llm.get_by_role("button", name="获取模型列表").click()
            expect(llm.get_by_role("alert")).to_contain_text("401")
            expect(llm.get_by_role("alert")).to_contain_text("手动填写")
            address.fill(service.base + "/two/v1")
            expect(key).to_have_value("")
            key.fill(SECOND)
            text.fill("manual-name")
            llm.get_by_label("保存后设为当前供应商", exact=False).uncheck()
            save.click()
            expect(flash).to_contain_text("设置已保存")
            expect(text).to_have_value("text-alpha")
            assert active_settings(settings).llm_api_key.get_secret_value() == FIRST
            llm.get_by_label("LLM 供应商", exact=True).select_option(label="备用服务")
            save.click()
            expect(page.get_by_role("alert")).to_contain_text("请确认使用")
            expect(key).to_have_value("")
            expect(key).to_have_attribute("type", "password")
            fits(page)
            page.set_viewport_size({"width": 390, "height": 844})
            page.evaluate("window.scrollTo(0,0)")
            screenshot(page, "providers-confirm-phone")
            llm.get_by_label("确认使用「备用服务」").check()
            save.click()
            expect(flash).to_contain_text("设置已保存")
            page.reload()
            expect(text).to_have_value("manual-name")
            assert active_settings(settings).llm_api_key.get_secret_value() == SECOND
            assert active_settings(settings).image_api_key.get_secret_value() == IMAGE
            # Clicking the picker for a saved key starts a single read-only lookup. It
            # must never replace a custom model, auto-submit a test or require a refresh.
            before = len(service.requests)
            text.click()
            expect(llm.get_by_role("option", name="text-alpha")).to_be_visible()
            text.press("Escape")
            expect(text).to_have_value("manual-name")
            vision.click()
            expect(llm.get_by_role("option", name="vision-beta")).to_be_visible()
            vision.press("Escape")
            assert service.requests[before:] == [("/two/v1/models", SECOND, {})]
            page.get_by_label("单步超时（秒）").scroll_into_view_if_needed()
            expect(save).to_be_in_viewport()
            assert all(secret not in page.content() for secret in (FIRST, SECOND, IMAGE))
            store = page.evaluate("JSON.stringify([window.localStorage,window.sessionStorage])")
            assert all(secret not in store for secret in (FIRST, SECOND, IMAGE))
            page.set_viewport_size({"width": 320, "height": 730})
            address.fill(service.base + "/third/v1")
            save.click()
            expect(flash).to_contain_text("重新输入")
            llm.get_by_role("button", name="获取模型列表").click()
            expect(llm.get_by_role("alert")).to_contain_text("请先输入")
            assert all("/third/" not in path for path, _, _ in service.requests)
            llm.get_by_role("button", name="删除 LLM 供应商").click()
            dialog.get_by_role("button", name="确认删除").click()
            llm.get_by_label("确认使用「默认 LLM」").check()
            save.click()
            expect(flash).to_contain_text("设置已保存")
            expect(text).to_have_value("text-alpha")
            assert len(llm.get_by_label("LLM 供应商", exact=True).locator("option").all()) == 1
            assert not errors
            browser.close()


def test_review_ui_uses_original_by_default_and_reconfirms_after_another_save(
    engine, sessions, ideas, tmp_path
):
    settings = config(tmp_path)
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        claim = claim_step(db, "provider-test")
        bind_task(db, settings, key)
    failure = AppError(503, "model_connection", "请核对模型设置")
    fail_step(sessions, claim, failure)
    with serve(create_app(settings=settings, engine=engine)) as origin, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1360, "height": 900})
        page.set_default_timeout(10000)
        route = origin + "/#/studio/" + str(key)
        checkbox = page.get_by_label("重试时改用当前模型和运行设置")
        submit = page.get_by_role("button", name="已复核，重试")

        def update(model):
            body = edit(page.request.get(origin + URL).json())
            body["book"]["llm"][0].update(llm_model=model, api_key=SECOND)
            assert page.request.post(origin + URL, data=body).ok

        def retry(status):
            page.get_by_label("追加要求").fill("已核对账户与用量")
            with page.expect_response("**/commands") as result:
                submit.click()
            assert result.value.status == status

        update("new-profile")
        page.goto(route)
        expect(checkbox).to_be_visible()
        expect(checkbox).not_to_be_checked()
        retry(200)
        expect(submit).to_have_count(0)
        with sessions.begin() as db:
            assert db.get(Task, key).status == "queued"
            assert for_task(db, settings, key).llm_model == "text-alpha"
            claim = claim_step(db, "provider-test")
        fail_step(sessions, claim, failure)
        page.reload()
        checkbox.check()
        update("newest-profile")
        retry(409)
        expect(page.get_by_role("alert")).to_contain_text("其他窗口")
        expect(page.locator(".review-settings")).to_contain_text("newest-profile")
        expect(checkbox).not_to_be_checked()
        with sessions() as db:
            assert db.get(Task, key).status == "needs_review"
            assert for_task(db, settings, key).llm_model == "text-alpha"
        checkbox.check()
        screenshot(page, "providers-review")
        retry(200)
        expect(submit).to_have_count(0)
        with sessions() as db:
            assert db.get(Task, key).status == "queued"
            assert for_task(db, settings, key).llm_model == "newest-profile"
        assert FIRST not in page.content() and SECOND not in page.content()
        browser.close()


def test_editor_rejects_stale_save_preserves_draft_and_clears_keys(engine, tmp_path):
    settings = config(tmp_path)
    with serve(create_app(settings=settings, engine=engine)) as origin, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(10000)
        page.goto(origin + "/#/settings")
        llm = page.get_by_role("region", name="LLM 配置")
        key = llm.get_by_label("API Key", exact=True)
        key.fill(SECOND)
        nav = page.get_by_role("navigation").get_by_role("link", name="首页")
        cancelled = []

        def stay(dialog):
            cancelled.append(dialog.message)
            dialog.dismiss()

        page.once("dialog", stay)
        nav.click()
        expect(page).to_have_url(origin + "/#/settings")
        assert cancelled and "放弃未保存" in cancelled[0]
        expect(key).to_have_value(SECOND)
        other = edit(page.request.get(origin + URL).json())
        other["book"]["llm"][0]["llm_model"] = "from-other-window"
        assert page.request.post(origin + URL, data=other).ok
        save = page.get_by_role("button", name="保存设置")
        save.click()
        expect(page.locator(".runtime-head")).to_contain_text("其他窗口")
        expect(key).to_have_value(SECOND)
        assert active_settings(settings).llm_api_key.get_secret_value() == FIRST
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="重新读取").click()
        expect(llm.get_by_label("文本模型", exact=True)).to_have_value("from-other-window")
        expect(key).to_have_value("")
        llm.get_by_role("button", name="清除密钥").click()
        expect(key).to_have_attribute("placeholder", "保存后移除密钥")
        llm.get_by_role("button", name="撤销清除").click()
        assert "8123" in key.get_attribute("placeholder")
        llm.get_by_role("button", name="清除密钥").click()
        save.click()
        expect(page.locator(".runtime-head")).to_contain_text("设置已保存")
        assert not active_settings(settings).llm_api_key
        nav.click()
        expect(page).to_have_url(origin + "/#/home")
        page.go_back()
        expect(key).to_have_attribute("placeholder", "粘贴供应商密钥")
        browser.close()
