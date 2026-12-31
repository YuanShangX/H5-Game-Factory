"""Exercise plan generation, command-driven revisions, gated resumption and snapshot safety."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import Settings, get_settings
from app.db.models import Build, Operation, Plan, Task
from app.db.models import TestCase as Case
from app.db.tasks import claim_step, start_idea_batch
from app.errors import AppError
from app.harness.context import Harness
from app.production import handlers
from app.production.reports import frozen_contract
from app.production.spec import DEVICES, Blueprint, FrozenPlan
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_decisions import source_id
from tests.test_workflow import command


def planning_task(db, idea):
    (key,) = start_idea_batch(db, uuid4(), [idea], mode="staged", gates=["plan"])
    row = db.get(Task, key)
    row.admitted_at = datetime.now(UTC)
    row.stage = "plan"
    return key


@pytest.mark.skipif(os.getenv("H5_LIVE_MODEL") != "1", reason="opt-in provider call")
def test_live_plan(engine, sessions):
    with sessions.begin() as db:
        key = planning_task(db, source_id(db))
    with checkpoints(engine, schema=None) as saver:
        w = Worker(Workflow(Harness(sessions, get_settings(), handlers()), saver))
        assert asyncio.run(w.once())
        assert not asyncio.run(w.once())
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "waiting_approval", task.reason
        body = db.get(Plan, task.plan_id).body
        spec = FrozenPlan.model_validate(body)
        print(spec.title, spec.rules, spec.controls, spec.round_end, spec.scenarios[1])
        assert spec.engine == "canvas2d"
        assert db.scalar(select(func.count()).select_from(Case)) == len(list(spec.cases()))
        assert all(token in str(body) for token in ["安抚", "松手", "巡逻"])
        assert all(op.op_key.startswith("model:plan") for op in db.scalars(select(Operation)))


def specimen():
    actions = [dict(op="tap", target="coin", path=[], hold_ms=0, duration_ms=0)]

    def scene(key, target, kind, value="", inputs=None):
        return dict(
            key=key,
            initial="初态",
            expected="测试预期",
            actions=inputs or [],
            checks=[dict(target=target, kind=kind, value=value)],
        )

    return dict(
        title="测试方案",
        engine="canvas2d",
        concept="收集",
        controls="点击",
        rules=["计一次", "收集一个"],
        feedback="发光",
        art="明亮",
        round_end="收集后结束",
        assets=[],
        performance=dict(first_frame_ms=3000, p95_frame_ms=80, max_bytes=2000000),
        scenarios=[
            scene("load", "game", "visible"),
            scene("play", "score", "number", "1", actions),
            scene("finish", "restart", "visible"),
            scene("restart", "score", "number", "0", [{**actions[0], "target": "restart"}]),
        ],
    )


def test_winding_uses_real_repeated_anchors_instead_of_placeholders():
    body = specimen()
    path = ["windRight", "windBottom", "windLeft", "windTop"] * 2
    body["scenarios"][2]["actions"] = [
        dict(op="drag", target="windHandle", path=path, hold_ms=120, duration_ms=3200)
    ]
    assert Blueprint.model_validate(body).scenarios[2].actions[0].path == path
    path[-1] = "windBottom2_placeholder"
    with pytest.raises(ValidationError, match="占位"):
        Blueprint.model_validate(body)


def test_full_round_fits_with_flight_waits_but_actions_and_time_are_bounded():
    body = specimen()
    throw = dict(op="drag", target="dart", path=["pull60"], hold_ms=80, duration_ms=250)
    wait = dict(op="wait", target="game", path=[], hold_ms=0, duration_ms=600)
    finish = body["scenarios"][2]
    finish["actions"] = [throw, wait] * 20
    assert len(Blueprint.model_validate(body).scenarios[2].actions) == 40
    finish["actions"] = [throw, wait] * 25
    with pytest.raises(ValidationError):
        Blueprint.model_validate(body)
    finish["actions"] = [throw, {**wait, "duration_ms": 9000}] * 20
    with pytest.raises(ValidationError, match="动作时间过长"):
        Blueprint.model_validate(body)


def test_reject_unsafe_or_empty_steps():
    for wrong in [
        dict(actions=[]),
        dict(checks=[]),
        dict(key="load"),
        dict(actions=[dict(op="tap", target="body script", path=[], hold_ms=0, duration_ms=0)]),
        dict(checks=[dict(target="score", kind="delta", value="nan")]),
    ]:
        spec = specimen()
        spec["scenarios"][1].update(wrong)
        with pytest.raises(ValidationError):
            Blueprint.model_validate(spec)


def test_edit_creates_new_frozen_snapshot(engine, sessions, ideas, monkeypatch):
    async def design(ctx, base):
        assert not base
        return Blueprint.model_validate(specimen())

    monkeypatch.setattr("app.production.planning.design", design)
    with sessions.begin() as db:
        key = planning_task(db, ideas[0])
    with checkpoints(engine, schema=None) as saver:
        w = Worker(Workflow(Harness(sessions, Settings(_env_file=None), handlers()), saver))
        assert asyncio.run(w.once())
        with sessions() as db:
            old = db.get(Task, key)
            assert old.status == "waiting_approval", old.reason
            old_id = old.plan_id
            old_gate = old.resume_data["gate_id"]
        fields = dict(text="改画风", locked=["分数不变"], edited_plan={**specimen(), "art": "星空"})
        assert command(sessions, key, "change", plan_id=uuid4(), **fields)["status"] == "rejected"
        assert command(sessions, key, "change", plan_id=old_id, **fields)["req_no"] == 2
        assert asyncio.run(w.once())
        with sessions() as db:
            task = db.get(Task, key)
            assert task.status == "waiting_approval" and task.plan_id != old_id, task.reason
            assert db.get(Plan, old_id).body["art"] == "明亮"
            changed = db.get(Plan, task.plan_id)
            assert changed.body["art"] == "星空" and changed.body["constraints"] == ["分数不变"]
            assert changed.frozen_at and db.scalar(select(func.count()).select_from(Case)) == 24
            gate = task.resume_data["gate_id"]
        assert command(sessions, key, "approve", req_no=2, gate_id=old_gate)["status"] == "rejected"
        assert command(sessions, key, "approve", req_no=2, gate_id=gate)["status"] == "applied"
        assert asyncio.run(w.once())
    with sessions() as db:
        assert db.get(Task, key).stage == "assets"


def test_followup_during_pause_keeps_unprocessed_manual_changes(
    engine, sessions, ideas, monkeypatch
):
    prior_designs = []

    async def design(ctx, base):
        prior_designs.append(base)
        if not base:
            return Blueprint.model_validate(specimen())
        proposal = base.model_dump(include=set(Blueprint.model_fields))
        proposal["feedback"] = "计分时星星闪动"
        return Blueprint.model_validate(proposal)

    monkeypatch.setattr("app.production.planning.design", design)
    with sessions.begin() as db:
        key = planning_task(db, ideas[0])
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(Workflow(Harness(sessions, Settings(_env_file=None), handlers()), saver))
        assert asyncio.run(worker.once())
        with sessions() as db:
            task = db.get(Task, key)
            original, gate = task.plan_id, task.resume_data["gate_id"]
        assert command(sessions, key, "pause")["status"] == "applied"
        manual = {**specimen(), "art": "深蓝色星空"}
        manual["scenarios"][1]["expected"] = "第一枚金币恰好加一分"
        result = command(
            sessions,
            key,
            "change",
            plan_id=original,
            edited_plan=manual,
            text="手动修订方案",
            locked=["只计一次"],
        )
        assert result["status"] == "applied"
        for n, text in enumerate(["增加计分反馈", "计分时让星星闪动"], start=2):
            assert command(sessions, key, "change", req_no=n, text=text)["status"] == "applied"
        assert not asyncio.run(worker.once())
        assert command(sessions, key, "resume", req_no=4)["status"] == "applied"
        assert asyncio.run(worker.once())
        assert len(prior_designs) == 2 and prior_designs[-1].art == manual["art"]
        with sessions() as db:
            task = db.get(Task, key)
            assert task.status == "waiting_approval" and task.resume_data["gate_id"] != gate
            revised = db.get(Plan, task.plan_id).body
            assert revised["art"] == manual["art"] and revised["feedback"] == "计分时星星闪动"
            assert revised["scenarios"][1] == manual["scenarios"][1]
            assert revised["constraints"] == ["只计一次"]
            assert db.get(Plan, original).body["art"] == "明亮"
            assert db.scalar(select(func.count()).select_from(Plan)) == 2


def test_frozen_contract_checks_required_cases_in_the_current_scope(sessions, ideas):
    spec = FrozenPlan(**specimen(), schema_version=1, devices=list(DEVICES), constraints=[])
    with sessions() as db:
        key = planning_task(db, ideas[0])
        claim = claim_step(db, "worker")
        plan = Plan(task_id=key, req_no=1, run_id=claim.run_id, body=spec.model_dump(mode="json"))
        db.add(plan)
        db.flush()
        db.add_all(
            Case(plan_id=plan.id, case_key=k, scope="all", scenario=v) for k, v in spec.cases()
        )
        db.add(Case(plan_id=plan.id, case_key="extra", scope="package", required=True, scenario={}))
        db.flush()
        build = Build(plan_id=plan.id, task_id=key, req_no=1)
        with pytest.raises(AppError, match="冻结方案不一致"):
            frozen_contract(db, plan, build, "polish")
        plan.frozen_at = datetime.now(UTC)
        db.flush()
        build.req_no += 1
        with pytest.raises(AppError, match="冻结方案不一致"):
            frozen_contract(db, plan, build, "package")
        build.req_no = plan.req_no
        assert frozen_contract(db, plan, build, "polish") == spec
        with pytest.raises(AppError, match="冻结用例与方案不符"):
            frozen_contract(db, plan, build, "package")
