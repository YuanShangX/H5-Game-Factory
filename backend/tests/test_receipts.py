"""C04 and C05. Real transaction boundaries with a counted HTTP provider fixture."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx2 as httpx
import pytest
from PIL import Image
from sqlalchemy import func, select

from app.ai.gateway import Reply, prompt
from app.ai.receipts import lookup
from app.config import Settings
from app.db.models import Asset, Event, Operation, Run, Task
from app.db.operations import record_operation
from app.db.tasks import claim_step, recover_expired, set_paused, start_idea_batch
from app.errors import AppError
from app.harness import actions
from app.harness.actions import model_call, reserve, settle
from app.harness.context import Context, Harness, Obsolete, StepResult
from app.harness.files import fingerprint
from app.harness.receipts import Receipt, save_receipt
from app.production.assets import original
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.reconciliation import Accounting, account, reconcile, recover_receipts
from app.workflow.transitions import fail_step, record_discard
from app.workflow.worker import Worker
from tests.test_gateway import provider, sse
from tests.test_harness import claimed
from tests.test_live_model import solid
from tests.test_workflow import command


def expire(sessions, claim):
    with sessions.begin() as db:
        db.get(Task, claim.task_id).lease_until = datetime.now(UTC) - timedelta(seconds=10)


def test_restart_between_receipt_and_business_commit(
    sessions, engine, ideas, tmp_path, monkeypatch
):
    calls = []

    def post(req):
        calls.append(req)
        return sse([{"content": "真实 HTTP 边界测试"}])

    gateway = provider(post)
    settings = gateway.settings
    settings.data_root = tmp_path
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1], currency="CNY", budget=Decimal(1))
        claim = claim_step(db, "crash")
    settings.price_currency = "CNY"
    settings.input_per_million = Decimal(3)
    settings.output_per_million = Decimal(5)
    ctx = Context.load(sessions, settings, claim, gateway)
    normal = actions.settle

    def down(*args, **kwargs):
        if args[2] == "succeeded":
            raise ConnectionError("database went away")
        return normal(*args, **kwargs)

    async def handler(context):
        answer = await model_call(context, "choice", prompt("rules", "play"))
        assert answer.text == "真实 HTTP 边界测试"
        return StepResult(outcome="skip", summary=answer.text, data={"evidence": {"quality": 30}})

    with monkeypatch.context() as m:
        m.setattr(actions, "settle", down)
        with pytest.raises(ConnectionError):
            asyncio.run(handler(ctx))
    with sessions() as db:
        op = db.scalar(select(Operation))
        assert op.status == "submitted" and op.reserved_cost > 0
        assert (tmp_path / f"receipts/{op.id}.json").is_file()
    expire(sessions, claim)
    settings.input_per_million = Decimal(20)
    with checkpoints(engine, schema=None) as saver:
        w = Worker(
            Workflow(Harness(sessions, settings, {"evaluate": handler}, gateway=gateway), saver)
        )
        assert asyncio.run(w.once())
        assert not asyncio.run(w.once())
    assert asyncio.run(reconcile(sessions, settings, op.id))["source"] == "database"
    assert len(calls) == 1
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "skipped" and task.step_no == 1, task.reason
        settled = db.get(Operation, op.id)
        assert settled.actual_cost == Decimal("0.000036") and settled.reserved_cost == 0
        assert db.get(Run, claim.run_id).status == "expired"
        assert (
            db.scalar(
                select(func.count()).select_from(Event).where(Event.kind == "operation.succeeded")
            )
            == 1
        )


def submitted(sessions, ideas, tmp_path):
    claim = claimed(sessions, ideas, "evaluate")
    settings = Settings(
        _env_file=None,
        data_root=tmp_path,
        llm_base_url="https://vendor.invalid/v1",
        llm_model="test",
        llm_api_key="for-test",
        llm_receipt_path="receipts/",
    )
    ctx = Context.load(sessions, settings, claim)
    ticket = reserve(ctx, "model:selection", actions._provider(ctx, "test"), "a" * 64, Decimal(100))
    settle(ctx, ticket, "submitted", result={"request": {"unit": "TOK", "tools": []}})
    expire(sessions, claim)
    with sessions.begin() as db:
        assert recover_expired(db) == claim.task_id
    return ctx, ticket


def reply(ticket):
    return Receipt(
        operation_id=ticket.id,
        provider_id="ext-11",
        reply=Reply(
            model="test",
            provider_id="ext-11",
            text="captured",
            calls=[],
            input_tokens=8,
            output_tokens=12,
        ),
    )


def test_same_provider_get_only_and_late_fenced_result(sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    key = ctx.claim.task_id
    calls = []

    def get(req):
        calls.append(req)
        assert (
            req.method == "GET"
            and str(req.url) == f"https://vendor.invalid/v1/receipts/{ticket.id}"
        )
        assert req.headers["authorization"] == "Bearer for-test"
        with sessions.begin() as db:
            assert db.get(Task, key, with_for_update={"nowait": True}).status == "needs_review"
        return httpx.Response(200, json=reply(ticket).model_dump(mode="json"))

    mock = httpx.MockTransport(get)
    other = ctx.settings.model_copy(update={"llm_base_url": "https://unrelated.invalid/v1"})
    assert (
        asyncio.run(lookup(other, ticket.provider, ticket.id, transport=mock)) is None and not calls
    )
    assert asyncio.run(reconcile(sessions, ctx.settings, ticket.id, transport=mock))["resumed"]
    with sessions.begin() as db:
        latest = claim_step(db, "new")
        assert latest.step_no == ctx.claim.step_no and latest.run_id != ctx.claim.run_id
        assert db.get(Operation, ticket.id).actual_cost == 20
        assert not record_operation(
            db,
            ticket.id,
            status="succeeded",
            actual_cost=Decimal(20),
            result=reply(ticket).model_result("TOK"),
            external_id="ext-11",
        )
    assert record_discard(sessions, ctx.claim)
    assert not record_discard(sessions, ctx.claim)
    assert (
        asyncio.run(reconcile(sessions, ctx.settings, ticket.id, transport=mock))["source"]
        == "database"
    )
    assert len(calls) == 1
    with sessions() as db:
        task = db.get(Task, key)
        assert task.active_run_id == latest.run_id
        events = list(db.scalars(select(Event).where(Event.task_id == key).order_by(Event.seq)))
        assert [e.seq for e in events] == list(range(1, task.event_seq + 1))
        assert events[-1].kind == "step.discarded"


def test_incompatible_lookup_does_not_poison_original_receipt(sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)

    def check(record):
        mock = httpx.MockTransport(
            lambda req: httpx.Response(200, json=record.model_dump(mode="json"))
        )
        return asyncio.run(reconcile(sessions, ctx.settings, ticket.id, transport=mock))

    for rejected in (
        Receipt(
            operation_id=ticket.id,
            provider_id="ext-11",
            currency="USD",
            status="failed",
            actual_cost=15,
        ),
        Receipt(operation_id=ticket.id, provider_id="ext-11", b64_json="YQ=="),
    ):
        with pytest.raises(AppError, match="不一致"):
            check(rejected)
        assert not (tmp_path / f"receipts/{ticket.id}.json").exists()
    assert check(reply(ticket))["resumed"]
    with sessions() as db:
        assert db.get(Operation, ticket.id).actual_cost == 20


def test_unknown_never_reposted_conflicting_and_tampered_receipts(sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    calls = []

    def check(status, body=None):
        def get(req):
            calls.append(req.method)
            return httpx.Response(status, json=body)

        return asyncio.run(
            reconcile(sessions, ctx.settings, ticket.id, transport=httpx.MockTransport(get))
        )

    for status in (202, 404):
        assert check(status)["source"] == "unconfirmed"
    with pytest.raises(AppError):
        check(200, {**reply(ticket).model_dump(mode="json"), "operation_id": str(uuid4())})
    with pytest.raises(AppError):
        check(307)
    with sessions.begin() as db:
        record_operation(db, ticket.id, status="unknown")
        with pytest.raises(ValueError, match="未知"):
            record_operation(db, ticket.id, status="submitted")
    save_receipt(tmp_path, ctx.claim.task_id, ticket, reply(ticket))
    file = tmp_path / f"receipts/{ticket.id}.json"
    file.write_bytes(file.read_bytes().replace(b"captured", b"replaced"))
    with pytest.raises(AppError, match="损坏"):
        check(200)
    assert calls == ["GET"] * 4
    assert command(sessions, ctx.claim.task_id, "resolve", text="尝试继续")["status"] == "rejected"
    with sessions() as db:
        assert db.get(Task, ctx.claim.task_id).status == "needs_review"
        assert db.get(Operation, ticket.id).reserved_cost == 100


def test_manual_accounting_does_not_fabricate_reply(sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    proof = Accounting(
        input_hash=ticket.input_hash,
        provider=ticket.provider,
        provider_id="abc-22",
        unit="TOK",
        actual_cost=25,
        outcome="billed_without_result",
        evidence="费用凭证单第 22 行",
    )
    for patch in ({"input_hash": "1" * 64}, {"unit": "USD"}, {"outcome": "confirmed_reply"}):
        with pytest.raises(AppError):
            account(sessions, ctx.settings, ticket.id, proof.model_copy(update=patch))
    assert not account(sessions, ctx.settings, ticket.id, proof)["replayed"]
    assert account(sessions, ctx.settings, ticket.id, proof)["replayed"]
    with pytest.raises(AppError):
        account(
            sessions,
            ctx.settings,
            ticket.id,
            proof.model_copy(update={"actual_cost": Decimal(123)}),
        )
    asyncio.run(recover_receipts(sessions, ctx.settings))
    with sessions() as db:
        op = db.get(Operation, ticket.id)
        assert op.status == "failed" and op.actual_cost == 25 and not op.reserved_cost
        assert "reply" not in op.result and db.get(Task, op.task_id).status == "needs_review"
        assert (
            db.scalar(
                select(func.count()).select_from(Event).where(Event.kind == "receipt.accounted")
            )
            == 1
        )
    assert (
        command(sessions, ctx.claim.task_id, "resolve", text="已核实，授权独立尝试")["task_status"]
        == "queued"
    )


def test_manual_bill_cannot_override_captured_success(sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    proof = Accounting(
        input_hash=ticket.input_hash,
        provider=ticket.provider,
        provider_id="ext-11",
        unit="TOK",
        actual_cost=20,
        outcome="failed",
        evidence="测试账单编号 11",
    )
    save_receipt(tmp_path, ctx.claim.task_id, ticket, reply(ticket))
    with pytest.raises(AppError, match="本机已有回执"):
        account(sessions, ctx.settings, ticket.id, proof)
    with sessions() as db:
        assert db.get(Operation, ticket.id).reserved_cost == 100
    assert asyncio.run(reconcile(sessions, ctx.settings, ticket.id))["resumed"]
    with sessions() as db:
        op = db.get(Operation, ticket.id)
        assert op.actual_cost == 20 and op.result["reply"]["text"] == "captured"


def test_bill_for_missing_usage_during_pause_needs_review_before_replay(sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    key = ctx.claim.task_id
    partial = reply(ticket)
    partial.reply.input_tokens = None
    assert command(sessions, key, "pause")["task_status"] == "paused"
    save_receipt(tmp_path, key, ticket, partial)
    assert asyncio.run(reconcile(sessions, ctx.settings, ticket.id))["status"] == "unknown"
    proof = Accounting(
        input_hash=ticket.input_hash,
        provider=ticket.provider,
        provider_id="ext-11",
        unit="TOK",
        actual_cost=20,
        outcome="confirmed_reply",
        evidence="供应商账单第 11 行",
    )
    for invalid in ({"outcome": "cancelled"}, {"provider_id": "unrelated"}):
        with pytest.raises(AppError):
            account(sessions, ctx.settings, ticket.id, proof.model_copy(update=invalid))
    assert account(sessions, ctx.settings, ticket.id, proof)["status"] == "succeeded"
    with sessions() as db:
        assert db.get(Task, key).status == "paused"
    assert command(sessions, key, "resume")["task_status"] == "needs_review"
    asyncio.run(recover_receipts(sessions, ctx.settings))
    with sessions() as db:
        assert db.get(Task, key).status == "needs_review"
        assert "复用" in db.get(Task, key).reason
    assert command(sessions, key, "resolve", text="核实原账单")["task_status"] == "queued"
    with sessions.begin() as db:
        fresh = claim_step(db, "restart")
    assert fresh.step_no == ctx.claim.step_no
    now = Context.load(sessions, ctx.settings, fresh)
    replay = reserve(now, "model:selection", ticket.provider, ticket.input_hash, Decimal(100))
    assert replay.id == ticket.id and replay.prior["reply"]["text"] == "captured"


def test_paused_before_post_loses_authority(sessions, ideas, tmp_path):
    claim = claimed(sessions, ideas)
    ctx = Context.load(sessions, Settings(_env_file=None, data_root=tmp_path), claim)
    ticket = reserve(ctx, "model:edit:1", "chat:vendor:test", "2" * 64, Decimal(50))
    with sessions.begin() as db:
        set_paused(db, claim.task_id, uuid4(), claim.req_no, paused=True)
    with pytest.raises(Obsolete):
        settle(ctx, ticket, "submitted")
    with sessions() as db:
        assert db.get(Operation, ticket.id).status == "reserved"


def test_pausing_an_inflight_call_only_drains_the_original_receipt(sessions, ideas, tmp_path):
    claim = claimed(sessions, ideas, "evaluate")
    calls = []

    async def run():
        sent = asyncio.Event()
        release = asyncio.Event()

        async def service(req):
            calls.append(req.headers["idempotency-key"])
            sent.set()
            await release.wait()
            return sse([{"content": "one answer"}])

        gateway = provider(service)
        gateway.settings.data_root = tmp_path
        ctx = Context.load(sessions, gateway.settings, claim, gateway)

        async def agent():
            await model_call(ctx, "selection", prompt("rules", "one"))
            await model_call(ctx, "plan", prompt("rules", "two"))

        run = asyncio.create_task(agent())
        await asyncio.wait_for(sent.wait(), 5)
        command(sessions, claim.task_id, "pause")
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        release.set()
        await asyncio.wait_for(actions.drain_receipts(), 5)
        with sessions.begin() as db:
            task = db.get(Task, claim.task_id)
            assert task.status == "paused" and not task.active_run_id
            op = db.scalars(select(Operation)).one()
            assert op.status == "succeeded" and op.actual_cost == 10
        assert command(sessions, claim.task_id, "resume")["task_status"] == "queued"
        with sessions.begin() as db:
            new = claim_step(db, "restart")
        context = Context.load(sessions, gateway.settings, new, gateway)
        assert (await model_call(context, "selection", prompt("rules", "one"))).text == "one answer"
        assert len(calls) == 1

    asyncio.run(run())


def test_recovered_image_respects_original_license_dimensions_and_price(sessions, ideas, tmp_path):
    claim = claimed(sessions, ideas, "assets")
    settings = Settings(
        _env_file=None, data_root=tmp_path, image_model="changed", image_usage_terms="different"
    )
    ctx = Context.load(sessions, settings, claim)
    ticket = reserve(ctx, "asset:seed", "images:vendor:original", fingerprint("seed"), Decimal(24))
    spec = dict(
        key="seed", description="种子", method="image", phase="prototype", width=80, height=120
    )
    contract = {"spec": spec, "unit": "TOK", "cost": "24", "terms": "原许可"}
    settle(ctx, ticket, "submitted", result={"request": contract})
    receipt = Receipt(
        operation_id=ticket.id, provider_id="img-1", b64_json=base64.b64encode(solid(0)).decode()
    )
    save_receipt(tmp_path, claim.task_id, ticket, receipt)
    fail_step(sessions, claim, AppError(503, "worker_error", "中断"))

    async def race():
        await asyncio.gather(*(reconcile(sessions, settings, ticket.id) for _ in range(3)))

    asyncio.run(race())
    with sessions() as db:
        asset = db.scalars(select(Asset)).one()
        assert asset.usage_terms == "原许可" and "original" in asset.source
        with Image.open(original(tmp_path, asset)) as img:
            assert img.size == (80, 120)
        assert db.get(Operation, ticket.id).actual_cost == 24
        assert db.get(Task, claim.task_id).status == "queued"
