"""A real PostgreSQL checkpointer and independent queue transactions. Stage handlers are test fixtures."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db.models import Decision, Plan, Requirement, Run, Task
from app.db.models import TestCase as Case
from app.db.tasks import claim_step, start_idea_batch
from app.errors import AppError
from app.harness.context import Harness, StepResult
from app.workflow.checkpoints import checkpoints
from app.workflow.commands import Instruction, send_command, watch
from app.workflow.graph import Workflow
from app.workflow.transitions import destination
from app.workflow.worker import Worker


async def recommend(ctx):
    return StepResult(
        outcome="recommend", summary="本次测试推荐", data={"evidence": {"quality": 7}}
    )


async def plan(ctx):
    with ctx.sessions.begin() as db:
        p = Plan(
            task_id=ctx.claim.task_id,
            req_no=ctx.claim.req_no,
            run_id=ctx.claim.run_id,
            body={"test": True},
        )
        db.add(p)
        db.flush()
        db.add_all(
            [
                Case(plan_id=p.id, case_key=key, scope="all", scenario={})
                for key in ["load", "play", "finish", "restart"]
            ]
        )
        db.flush()
        p.frozen_at = datetime.now(UTC)
    return StepResult(outcome="ready", summary="测试方案", data={"plan_id": str(p.id)})


def worker(sessions, saver, **handlers):
    return Worker(Workflow(Harness(sessions, Settings(_env_file=None), handlers), saver))


def command(sessions, key, kind, req_no=1, **kwargs):
    with sessions.begin() as db:
        return send_command(
            db, key, Instruction(kind=kind, req_no=req_no, command_id=uuid4(), **kwargs)
        )


def test_postgres_interrupt_restart_no_reexecution(sessions, engine, ideas):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1], mode="staged", gates=["plan"])
    with checkpoints(engine, schema=None) as saver:
        w = worker(sessions, saver, evaluate=recommend, plan=plan)
        assert asyncio.run(w.once())
        with sessions.begin() as db:
            task = db.get(Task, key)
            assert task.stage == "plan" and task.admitted_at and task.step_no == 2, task.reason
        assert asyncio.run(w.once())
        with sessions.begin() as db:
            task = db.get(Task, key)
            assert task.status == "waiting_approval" and task.plan_id and not task.active_run_id, (
                task.reason
            )
            saved = task.resume_data
            assert saved["gate_checkpoint"] and saved["gate_thread"]
            assert db.scalar(select(func.count()).select_from(Plan)) == 1
        assert not asyncio.run(w.once())
    command(sessions, key, "pause")
    command(sessions, key, "resume")
    assert command(sessions, key, "approve", gate_id=uuid4())["status"] == "rejected"
    assert command(sessions, key, "approve", gate_id=saved["gate_id"])["status"] == "applied"
    with checkpoints(engine, schema=None) as saver:
        w = worker(sessions, saver)
        assert asyncio.run(w.once())
    with sessions.begin() as db:
        task = db.get(Task, key)
        assert task.status == "queued" and task.stage == "assets" and task.step_no == 3, task.reason
        assert db.scalar(select(func.count()).select_from(Plan)) == 1
        assert db.scalar(select(func.count()).select_from(Decision)) == 1
        events = watch(db, key, 2)
        assert [e["seq"] for e in events] == list(range(3, task.event_seq + 1))
        assert len(list(db.scalars(select(Run).where(Run.thread_id == saved["gate_thread"])))) == 2


def test_change_replay_pause_cancel_and_late_worker(sessions, ideas):
    change = Instruction(
        command_id=uuid4(), kind="change", req_no=1, text="加烟花，不动速度", locked=["速度不变"]
    )
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        old = claim_step(db, "old")
    with sessions.begin() as db:
        result = send_command(db, key, change)
        assert result["status"] == "applied" and result["req_no"] == 2
        assert db.get(Run, old.run_id).status == "obsolete"
    with sessions.begin() as db:
        assert send_command(db, key, change) == result
        with pytest.raises(AppError):
            send_command(db, key, change.model_copy(update={"text": "冲突"}))
    command(sessions, key, "pause", 2)
    assert command(sessions, key, "change", 2, text="改成蓝色")["task_status"] == "paused"
    command(sessions, key, "resume", 3)
    with sessions.begin() as db:
        req = db.get(Requirement, (key, 3))
        assert req.constraints_json == ["速度不变"]
        assert db.get(Task, key).status == "queued"
    assert command(sessions, key, "cancel", 3)["task_status"] == "cancelled"
    assert command(sessions, key, "resume", 3)["status"] == "rejected"


def test_timeout_is_not_a_skip_and_retry_preserves_step(sessions, engine, ideas):
    async def uncertain(ctx):
        raise AppError(504, "model_timeout", "结果未知")

    async def transient(ctx):
        raise AppError(503, "storage_busy", "临时占用")

    with sessions.begin() as db:
        ids = start_idea_batch(db, uuid4(), ideas)
    with checkpoints(engine, schema=None) as saver:
        assert asyncio.run(worker(sessions, saver, evaluate=uncertain).once())
        assert asyncio.run(worker(sessions, saver, evaluate=transient).once())
    with sessions.begin() as db:
        tasks = [db.get(Task, key) for key in ids]
        assert {t.status for t in tasks} == {"needs_review", "queued"}
        assert all(t.step_no == 1 and not t.active_run_id for t in tasks)
        assert db.scalar(select(Decision)) is None
        assert next(t for t in tasks if t.status == "queued").ready_at > datetime.now(UTC)


def test_stage_outcomes_do_not_bypass_browser_or_delivery():
    assert destination("test", "prototype", "pass") == "judge"
    assert destination("test", "polish", "pass") == "package"
    assert destination("judge", "prototype", "adjust") == "plan"
    assert destination("judge", "prototype", "shelve") == "shelved"
    assert destination("verify", "polish", "repair_package") == "package"
    for stage, phase, outcome in [
        ("evaluate", "prototype", "pass"),
        ("test", "polish", "repair_package"),
        ("verify", "prototype", "pass"),
    ]:
        with pytest.raises(AppError):
            destination(stage, phase, outcome)


def test_limited_selection_does_not_start_early(sessions, engine, ideas):
    from app.workflow.selection import allocate

    with sessions.begin() as db:
        ids = start_idea_batch(db, uuid4(), ideas, selection_limit=1)
    with checkpoints(engine, schema=None) as saver:
        w = worker(sessions, saver, evaluate=recommend)
        assert asyncio.run(w.once())
        with sessions.begin() as db:
            assert allocate(db) == 0
        assert asyncio.run(w.once())
        with sessions.begin() as db:
            assert allocate(db) == 2
        with sessions.begin() as db:
            assert allocate(db) == 0
            tasks = [db.get(Task, key) for key in ids]
            assert len([t for t in tasks if t.admitted_at]) == 1
            assert {t.status for t in tasks} == {"queued", "skipped"}


def test_missing_stage_evidence_never_advances(sessions, engine, ideas):
    async def missing(ctx):
        return StepResult(outcome="ready", summary="no artifacts")

    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        db.get(Task, key).stage = "plan"
    with checkpoints(engine, schema=None) as saver:
        assert asyncio.run(worker(sessions, saver, plan=missing).once())
    with sessions.begin() as db:
        task = db.get(Task, key)
        assert task.status == "needs_review" and task.stage == "plan" and task.plan_id is None
