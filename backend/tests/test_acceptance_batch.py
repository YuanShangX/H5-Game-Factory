"""Read-only audit of the recorded C03 session and both actual production archives."""

import json
import os
from collections import Counter
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.config import get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import Build, Event, Operation, Plan, Release, Run, Task
from app.db.models import TestRun as Report
from app.db.operations import batch_usage
from app.harness.files import sha
from app.harness.receipts import read_receipt
from app.main import create_app
from app.production.releases import load_product, materials
from app.production.spec import FrozenPlan
from tests.test_studio import screenshot, serve

pytestmark = pytest.mark.skipif(
    not os.getenv("H5_AUDIT_BATCH"), reason="requires captured M3 batch"
)


@pytest.fixture(scope="module")
def captured():
    directory = Path(os.environ["H5_AUDIT_BATCH"])
    settings = get_settings()
    engine = build_engine(settings.sqlalchemy_url)
    try:
        yield session_factory(engine), settings.data_root, directory
    finally:
        engine.dispose()


def _file(folder, name):
    return json.loads((folder / (name + ".json")).read_bytes())


def test_two_workers_pause_disconnect_and_restart(captured):
    sessions, root, folder = captured
    active = _file(folder, "02-active")
    closed = _file(folder, "03-closed")
    background = _file(folder, "04-background")
    before, after = (_file(folder, name) for name in ("06-gates", "07-restart"))
    assert before["tasks"] == after["tasks"]
    assert before["batch"]["counts"] == {"waiting_approval": 2}
    assert before["batch"]["spent"] == after["batch"]["spent"]
    assert before["batch"]["held"] == after["batch"]["held"] == "0"
    assert active["pending"] == 2 and active["counts"] == {"running": 2}
    assert len({o["worker_id"] for o in active["operations"]}) == 2
    assert all(
        o["status"] == "submitted" and o["op_key"] == "model:selection"
        for o in active["operations"]
    )
    assert closed["receipt"]["task_status"] == "paused"
    pause, other = background["events"]
    assert pause["payload"]["command_id"] == closed["receipt"]["command_id"]
    assert pause["task_id"] != other["task_id"] and other["payload"]["stage"] == "plan"
    assert (
        datetime.fromisoformat(closed["at"])
        < datetime.fromisoformat(other["created_at"])
        < datetime.fromisoformat(background["seen"])
    )
    with sessions() as db:
        task = db.get(Task, UUID(pause["task_id"]))
        assert task.batch_id == UUID(active["id"]) == UUID(after["batch"]["id"])
        events = list(db.scalars(select(Event).where(Event.task_id == task.id).order_by(Event.seq)))
        assert [e.seq for e in events] == list(range(1, task.event_seq + 1))
        resume = next(e for e in events if e.payload.get("command") == "resume")
        assert resume.created_at > datetime.fromisoformat(background["seen"])
        during = [e for e in events if pause["seq"] < e.seq < resume.seq]
        assert not any(
            e.kind in {"step.started", "operation.submitted", "operation.reserved"} for e in during
        )
        assert any(e.kind == "operation.succeeded" for e in during)
        one = db.scalars(
            select(Operation).where(
                Operation.task_id == task.id, Operation.op_key == "model:selection"
            )
        ).one()
        assert one.status == "succeeded" and one.actual_cost > 0 and not one.reserved_cost
        assert str(one.id) in {o["id"] for o in active["operations"]}
        assert read_receipt(root, task.id, one).model_result("TOK") == one.result


def test_batch_billing_and_completed_parallel_products(captured):
    sessions, root, folder = captured
    batch = _file(folder, "02-active")
    key = UUID(batch["id"])
    with sessions() as db:
        tasks = list(db.scalars(select(Task).where(Task.batch_id == key)))
        assert len(tasks) == 2 and all(t.status == "delivered" and t.admitted_at for t in tasks)
        operations = list(
            db.scalars(select(Operation).where(Operation.task_id.in_([t.id for t in tasks])))
        )
        submissions = Counter(
            db.scalars(
                select(Event.payload["operation_id"].astext).where(
                    Event.task_id.in_([t.id for t in tasks]), Event.kind == "operation.submitted"
                )
            )
        )
        spent, held = batch_usage(db, key)
        assert held == 0 and 0 < spent <= int(batch["budget"])
        calls = [o for o in operations if o.provider.startswith("chat:")]
        assert calls and all(
            o.actual_cost == 0 for o in operations if not o.provider.startswith("chat:")
        )
        assert set(submissions) == {str(o.id) for o in calls}
        assert sum(o.actual_cost for o in calls) == spent
        archives = [t.candidate_build_id for t in tasks]
    for op in calls:
        assert op.status == "succeeded" and submissions[str(op.id)] == 1
        original = read_receipt(root, op.task_id, op)
        assert original.model_result("TOK") == op.result
        assert original.reply.input_tokens + original.reply.output_tokens == op.actual_cost
    scenarios = set()
    for key in archives:
        product = load_product(sessions, root, key)
        build = product.build
        assert sha(product.raw) == build.digest
        with sessions() as db:
            report = db.get(Report, db.get(Release, build.id).test_run_id)
            plan = FrozenPlan.model_validate(db.get(Plan, build.plan_id).body)
            assert report.scope == "package" and report.observed_digest == build.digest
            assert report.environment["archive"]["fresh"] and report.environment["offline"]
            assert report.environment["visual"]["outcome"] == "pass" and not report.blockers
            assert set(materials(db, build)) <= set(report.environment["loaded"])
            scenes = {s.key for s in plan.scenarios}
            scenarios.update(scenes)
            if "darts_exhausted" in scenes:
                old = list(
                    db.scalars(
                        select(Build)
                        .where(
                            Build.task_id == build.task_id,
                            Build.req_no < build.req_no,
                            Build.kind == "zip",
                        )
                        .order_by(Build.version_no)
                    )
                )
                assert old and all(not db.get(Release, b.id) for b in old)
                origin = db.get(Build, old[-1].source_preview_id)
                assert {n: a.id for n, a in materials(db, origin).items()} == {
                    n: a.id for n, a in materials(db, build).items()
                }
        evidence = root / "games" / str(build.game_id) / "evidence" / str(report.id)
        assert set(_file(evidence, "report")["cases"]) == set(dict(plan.cases()))
        for index, device in enumerate(plan.devices):
            suffix = "__" + device.name if index else ""

            _audit_round(evidence, build, suffix, device, scenes)
    assert {"wind_first_turn", "darts_exhausted"} <= scenarios


def test_recorded_attempt_inspection(captured):
    """Inspect both attempts at package verification without opening a new play session."""
    sessions, _, folder = captured
    batch = UUID(_file(folder, "02-active")["id"])
    with sessions() as db:
        task = (
            db.scalars(
                select(Task)
                .join(Run, Run.task_id == Task.id)
                .where(Task.batch_id == batch, Run.stage == "verify", Run.status == "obsolete")
            )
            .unique()
            .one()
        )
        build = db.get(Build, task.candidate_build_id)
        preview = db.get(Build, build.source_preview_id)
        report = db.get(Report, db.get(Release, build.id).test_run_id)
        plan = FrozenPlan.model_validate(db.get(Plan, build.plan_id).body)
        engine = db.get_bind()
    app = create_app(settings=get_settings(), engine=engine)
    with serve(app) as base, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1340, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:100]))
        page.goto(f"{base}/#/studio/{task.id}")
        expect(page.frame_locator("iframe").locator("#game")).to_be_visible(timeout=15000)
        page.locator(".step-progress summary").click()
        dialog = page.get_by_role("dialog")

        def inspect(stage, label):
            link = page.locator(".run-link").filter(has_text=stage).filter(has_text=label)
            link.first.click()
            expect(dialog).to_be_visible()
            expect(dialog.locator(".timeline")).to_contain_text("开始执行")

        def close():
            assert dialog.evaluate("el=>el.scrollWidth<=el.clientWidth")
            body = dialog.locator(".inspection-body")
            assert body.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
            body.evaluate("el=>el.scrollTop=el.scrollHeight")
            expect(dialog.get_by_role("button", name="关闭", exact=True)).to_be_in_viewport(ratio=1)
            page.keyboard.press("Escape")
            expect(dialog).not_to_be_visible()

        inspect("解压验收", "已失效")
        dialog.locator(".run-output > summary").click()
        expect(dialog).to_contain_text("暂无已封存的试玩报告")
        expect(dialog).not_to_contain_text("本轮验收通过")
        screenshot(page, "superseded-attempt", full_page=False)
        close()
        inspect("解压验收", "通过")
        dialog.locator(".run-output > summary").click()
        expect(dialog.locator(".test-case")).to_have_count(len(dict(plan.cases())))
        expect(dialog.locator(".report-view")).to_contain_text("本轮验收通过")
        expect(dialog.locator(".report-view code").first).to_have_text(str(report.id))
        expect(dialog.get_by_label("选择实测报告").locator("option")).to_have_count(1)
        screenshot(page, "verified-attempt", full_page=False)
        close()
        inspect("游戏开发", "已就绪")
        dialog.locator(".run-output > summary").click()
        expect(dialog.locator(".run-output")).to_contain_text(preview.git_commit)
        expect(dialog.locator(".run-output pre")).to_contain_text("src/main.ts")
        expect(dialog.locator(".timeline")).to_contain_text("调用工具")
        close()
        page.set_viewport_size({"width": 320, "height": 700})
        inspect("素材制作", "已就绪")
        image = dialog.locator(".timeline details").filter(has=page.locator("img")).first
        image.locator("summary").click()
        expect(image.locator("img")).to_be_visible()
        assert image.locator("img").evaluate(
            "async img => {await img.decode(); return img.naturalWidth>0}"
        )
        expect(image.locator(".event-fields")).to_contain_text("复用已有素材")
        expect(image.locator("pre")).to_have_count(0)
        screenshot(page, "asset-attempt-phone", full_page=False)
        image.get_by_role("button", name="查看完整事件字段").click()
        expect(image.locator("pre")).to_contain_text('"reused": true')
        close()
        inspect("AI 选题", "推荐立项")
        expect(dialog.locator(".text-panel")).to_contain_text("查看决策依据")
        dialog.get_by_text("查看决策依据").click()
        expect(dialog.locator(".text-panel details")).to_contain_text("玩法乐趣")
        close()
        assert not errors
        browser.close()


def _audit_round(evidence, build, suffix, device, scenes):
    def read(name):
        case = _file(evidence, name + suffix)
        assert case["outcome"] == "pass" and case["build_id"] == str(build.id)
        return case["actual"]

    assert read("play")["actions"][0]["input"] == ("touch" if device.touch else "mouse")
    assert read("finish")["after"]["restart"]["exposed"]
    if "wind_first_turn" in scenes:
        assert read("play")["after"]["installed"]["text"] == "1"
        for name, value in [
            ("wind_first_turn", "360"),
            ("wind_reverse", "270"),
            ("wind_segmented", "630"),
            ("wind_segmented_finish", "720"),
            ("restart", "0"),
        ]:
            assert read(name)["after"]["winding"]["text"] == value
        assert sum(a["elapsed_ms"] for a in read("timeout")["actions"]) >= 60000
    elif "darts_exhausted" in scenes:
        assert read("play")["after"]["score"]["text"] == "100"
        assert read("empty_target")["after"]["score"]["text"] == "100"
        assert read("twelve_hits_win")["after"]["score"]["text"] == "2100"
        assert not read("no_early_defeat")["after"]["result"]["visible"]
        exhausted = read("darts_exhausted")
        assert sum(a["op"] == "drag" for a in exhausted["actions"]) == 20
        assert exhausted["after"]["darts"]["text"] == "0"
        assert "飞镖耗尽" in exhausted["after"]["result"]["text"]
        assert read("restart")["after"]["darts"]["text"] == "20"
