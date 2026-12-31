"""Recovery never discards a paid predecessor or a user's original approval."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.ai.gateway import prompt
from app.config import Settings
from app.db.models import Command, Operation, Plan, Run, Task
from app.db.operations import batch_usage
from app.db.tasks import claim_step, recover_expired, start_idea_batch
from app.errors import AppError
from app.harness.actions import model_call, reserve, settle
from app.harness.context import Context, Harness, Obsolete
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.reconciliation import Accounting, account, recover_receipts
from app.workflow.transitions import fail_step, record_discard
from app.workflow.worker import Worker
from tests.test_gateway import provider, sse
from tests.test_harness import claimed
from tests.test_receipts import expire
from tests.test_workflow import command, plan


def test_approved_interruption_checkpoint_connection_replaced(engine, sessions, ideas, tmp_path):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1], mode="staged", gates=["plan"])
        db.get(Task, key).stage = "plan"
    settings = Settings(_env_file=None, data_root=tmp_path)
    with checkpoints(engine, schema=None) as saver:
        w = Worker(Workflow(Harness(sessions, settings, {"plan": plan}), saver))
        assert asyncio.run(w.once())
        with sessions() as db:
            saved = db.get(Task, key).resume_data
        approval = command(sessions, key, "approve", gate_id=saved["gate_id"])
        old = w.claim()
        expire(sessions, old)
        with sessions.begin() as db:
            assert recover_expired(db) == key
            assert db.get(Task, key).status == "needs_review"
            assert db.get(Task, key).resume_data["approved"] == approval["command_id"]
        with saver.conn.connection() as conn:
            prior = conn.info.backend_pid
            conn.close()
        with saver.conn.connection() as conn:
            assert conn.info.backend_pid != prior
        assert command(sessions, key, "resolve", text="核实原确认与中断位置")["status"] == "applied"
        assert asyncio.run(w.once())
        with pytest.raises(Obsolete):
            asyncio.run(w.flow.run(old))
        assert record_discard(sessions, old)
    with sessions() as db:
        task = db.get(Task, key)
        assert (task.status, task.stage, task.step_no) == ("queued", "assets", 2), task.reason
        assert (
            db.scalar(select(func.count()).select_from(Command).where(Command.kind == "approve"))
            == 1
        )
        assert db.scalar(select(func.count()).select_from(Plan)) == 1
        assert (
            db.scalar(select(func.count()).select_from(Run).where(Run.thread_id == old.thread_id))
            == 3
        )


def test_confirmed_failure_replaces_only_failed_request(sessions, ideas, tmp_path):
    calls = []

    def post(req):
        calls.append(req.headers["idempotency-key"])
        return sse([{"content": str(len(calls))}])

    gateway = provider(post)
    cfg = gateway.settings
    cfg.data_root = tmp_path
    claim = claimed(sessions, ideas, "assets")
    ctx = Context.load(sessions, cfg, claim, gateway)

    def original(context):
        return asyncio.run(model_call(context, "asset:first", prompt("rules", "first")))

    assert original(ctx).text == "1"
    lost = reserve(ctx, "asset:second", "images:test:provider", "3" * 64, Decimal(60))
    settle(ctx, lost, "submitted")
    settle(ctx, lost, "unknown")
    fail_step(sessions, claim, AppError(409, "image_unknown", "无法核对"))
    bill = Accounting(
        input_hash=lost.input_hash,
        provider=lost.provider,
        provider_id="invoice-21",
        unit="TOK",
        actual_cost=18,
        outcome="billed_without_result",
        evidence="服务台工单号 21",
    )
    account(sessions, cfg, lost.id, bill)
    assert (
        command(sessions, claim.task_id, "resolve", text="同意重做缺失的第二张")["task_status"]
        == "queued"
    )
    with sessions.begin() as db:
        retry = claim_step(db, "next")
    assert retry.step_no == claim.step_no
    now = Context.load(sessions, cfg, retry, gateway)
    assert original(now).text == "1" and len(calls) == 1
    second = reserve(now, "asset:second", lost.provider, lost.input_hash, Decimal(60))
    assert second.id != lost.id and second.prior is None
    settle(now, second, "submitted")
    settle(now, second, "succeeded", cost=Decimal(60), result={"test": True})
    assert reserve(now, "asset:second", lost.provider, lost.input_hash, Decimal(60)).prior == {
        "test": True
    }
    with sessions() as db:
        assert batch_usage(db, ctx.batch.id) == (88, 0)
        assert db.get(Operation, lost.id).status == "failed"
        assert db.get(Operation, second.id).op_key.endswith(str(lost.id))


@pytest.mark.parametrize("local", ["local.git", "local.media.v1", "local.compiler", "local.zip"])
def test_expired_private_output_cannot_wedge_resume(sessions, ideas, tmp_path, local):
    claim = claimed(sessions, ideas)
    cfg = Settings(_env_file=None, data_root=tmp_path)
    ctx = Context.load(sessions, cfg, claim)
    first = reserve(ctx, "source:1", local, "8" * 64)
    expire(sessions, claim)
    with sessions.begin() as db:
        recover_expired(db)
    asyncio.run(recover_receipts(sessions, cfg))
    with sessions.begin() as db:
        assert db.get(Task, claim.task_id).status == "queued"
        assert db.get(Operation, first.id).status == "cancelled"
        retry = claim_step(db, "next")
    now = Context.load(sessions, cfg, retry)
    replacement = reserve(now, "source:1", local, "8" * 64)
    assert replacement.id != first.id and replacement.prior is None
    with pytest.raises(AppError):
        settle(ctx, first, "succeeded", cost=Decimal(0), result={"late": True})
