"""Check the real production bundle, ZIP download and the selected baseline in Chromium."""

import asyncio
import io
import os
import zipfile
from uuid import UUID

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.config import get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import Build, Plan, Release, Requirement, Task
from app.harness.archive import unpack
from app.harness.files import file_digest
from app.harness.trials import run_trials
from app.main import create_app
from app.production.releases import load_product
from app.production.spec import FrozenPlan
from tests.test_archive import release_fixture
from tests.test_studio import screenshot, serve


def check_library(application, b, *, new_task=False):
    errors = []
    with serve(application) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 940})
        page.on("pageerror", lambda err: errors.append(str(err)[:160]))
        page.set_default_timeout(16000)
        page.goto(url + "/#/releases/" + str(b.id))
        card = page.locator(".release-card")
        expect(card).to_have_count(1)
        expect(page.get_by_alt_text("实测画面", exact=False)).to_be_visible()
        screenshot(page, "release" + str(b.version_no))

        def button(label):
            return page.get_by_role("button", name=label, exact=True)

        with page.expect_download() as received:
            button("下载 ZIP").click()
        artifact = received.value
        assert file_digest(artifact.path()) == b.digest
        downloaded = artifact.path().read_bytes()
        print("download", artifact.suggested_filename, b.id, b.digest, flush=True)
        button("试玩").click()
        frame = page.frame_locator("iframe")
        expect(frame.locator("#game")).to_be_visible(timeout=12000)
        screenshot(page, "release-play" + str(b.version_no))
        button("重载成品").click()
        expect(frame.locator("#game")).to_be_visible(timeout=12000)
        button("关闭").click()
        button("验收与版本").click()
        expect(page.locator(".report-view")).to_contain_text("本轮验收通过")
        expect(page.locator(".report-view select").first.locator("option:checked")).to_contain_text(
            "解压验收"
        )
        report = page.locator(".report-view")
        report.get_by_label("按设备筛选用例").select_option("phone")
        case = report.locator(".test-case").filter(
            has=page.locator("summary").filter(has_text="· 核心操作 ·")
        )
        case.locator("summary").click()
        expect(case.get_by_alt_text("play 实测截图")).to_be_visible()
        expect(case.get_by_label("选择实测动作")).to_have_count(0)
        case.get_by_role("button", name="查看操作").click()
        expect(case.get_by_label("选择实测动作")).to_be_visible()
        expect(case.locator(".trace-frame svg")).to_have_attribute("viewBox", "0 0 390 844")
        if new_task:
            expect(case.locator("output")).to_contain_text("第 1 / 1")
            expect(case.get_by_label("查看输入采样点")).to_have_count(0)
        else:
            slider = case.get_by_label("查看输入采样点")
            slider.press("Home")
            expect(case.locator("output")).to_contain_text("第 1 /")
            slider.press("ArrowRight")
            expect(case.locator("output")).to_contain_text("第 2 /")
            case.get_by_label("选择实测动作").select_option("1")
            expect(case.locator(".trace-frame svg")).to_have_count(0)
            expect(case.locator("output")).to_have_count(0)
        case.get_by_role("button", name="收起操作").click()
        expect(case.locator(".trace-controls")).to_have_count(0)
        body = page.get_by_role("dialog").locator(".inspection-body")
        body.evaluate("el=>el.scrollTop=el.scrollHeight")
        expect(button("关闭")).to_be_in_viewport(ratio=1)
        assert body.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        button("关闭").click()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(card).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        screenshot(page, "release-mobile" + str(b.version_no))
        if new_task:
            button("继续开发").click()
            page.get_by_label("修改要求").fill("让计分读数更大")
            page.get_by_label("需要保持不变的内容").fill("只计一次")
            page.get_by_label("策划完成后等我确认").check()
            button("创建精修任务").click()
            page.wait_for_url("**/#/studio/*")
            expect(frame.locator("#game")).to_be_visible()
            assert page.url.split("/")[-1] != str(b.task_id)
            page.get_by_role("button", name="实测", exact=True).click()
            expect(page.locator(".report-note")).to_contain_text("另一个任务")
            expect(page.locator(".report-view")).to_contain_text("本轮验收通过")
            expect(page.get_by_label("选择实测报告").locator("option:checked")).to_contain_text(
                f"v{b.version_no} · 解压验收"
            )
        else:
            button("验收与版本").click()
            button("查看方案、源码差异和版本对比").click()
            expect(page.get_by_label("试玩版本")).to_have_value(str(b.id))
            expect(frame.locator("#game")).to_be_visible(timeout=15000)
        # Chromium can briefly shrink the parent to 1x1 during a full-page capture.
        # Check the actual child viewport, including the transition back to mobile.
        page.set_viewport_size({"width": 1, "height": 1})
        viewport = frame.locator("html")
        assert viewport.evaluate("() => innerWidth > 0 && innerHeight > 0")
        page.set_viewport_size({"width": 320, "height": 700})
        expect(frame.locator("#game")).to_be_visible()
        assert viewport.evaluate("() => innerWidth > 200 && innerHeight > 200")
        screenshot(page, "studio-resized" + str(b.version_no))
        assert not errors, errors
        browser.close()
        return downloaded


def test_continue_real_downloadable_fixture(sessions, engine, ideas, tmp_path, monkeypatch):
    settings, task, build = release_fixture(sessions, engine, ideas, tmp_path, monkeypatch)
    check_library(create_app(settings=settings, engine=engine), build, new_task=True)
    with sessions() as db:
        child = db.scalars(select(Task).where(Task.id != task.id)).one()
        req = db.get(Requirement, (child.id, 1))
        assert child.stage == "plan" and child.phase == "polish" and child.game_id == task.game_id
        assert req.base_build_id == build.id and req.constraints_json == ["只计一次"]
        assert db.get(Release, build.id)


@pytest.mark.skipif(not os.getenv("H5_AUDIT_ZIP"), reason="requires a local release id")
def test_production_play_and_download(tmp_path):
    config = get_settings()
    engine = build_engine(config.sqlalchemy_url)
    sessions = session_factory(engine)
    try:
        product = load_product(sessions, config.data_root, UUID(os.environ["H5_AUDIT_ZIP"]))
        b = product.build
        with sessions() as db:
            spec = FrozenPlan.model_validate(db.get(Plan, b.plan_id).body)
        downloaded = check_library(create_app(settings=config, engine=engine), b)
        assert downloaded == product.raw
        with zipfile.ZipFile(io.BytesIO(downloaded)) as z:
            assert z.testzip() is None and "index.html" in z.namelist()
            assert set(z.namelist()) == set(product.files)
        site = tmp_path / "site"
        assert not unpack(downloaded, site, product.files)
        with sessions() as db:
            digest = db.get(Build, b.source_preview_id).digest
        core = spec.model_copy(update={"scenarios": spec.scenarios[:4]})
        trial = asyncio.run(run_trials(site, digest, core, tmp_path / "retest"))
        # Extra optional sounds need not be played during a core-only retest.
        assert all(v["outcome"] == "pass" for v in trial.results.values()), trial.blockers
        assert len(trial.results) == 4 * len(spec.devices)
        assert not [x for x in trial.blockers if "未加载的方案素材" not in x["reason"]], (
            trial.blockers
        )
    finally:
        engine.dispose()
