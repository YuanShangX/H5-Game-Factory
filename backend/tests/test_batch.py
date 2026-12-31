"""M3 concurrency, admission, accounting and private configuration boundary tests."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.ai.gateway import prompt
from app.config import Settings
from app.db.batches import adjust
from app.db.models import Batch, Event, Idea, Operation, Run, Task
from app.db.operations import batch_usage, record_operation, reserve_operation
from app.db.tasks import claim_step, start_idea_batch
from app.errors import AppError
from app.harness.actions import model_call, reserve, settle
from app.harness.context import Harness, StepResult
from app.harness.files import fingerprint
from app.main import create_app
from app.production.brief import brief, encode
from app.runtime import active_settings, load_options, save_options
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.pool import WorkerPool, capacity
from app.workflow.selection import allocate
from app.workflow.worker import Worker
from tests.test_gateway import provider, sse
from tests.test_receipts import submitted


@pytest.fixture
def client(tmp_path, engine):
    cfg = Settings(
        _env_file=None,
        data_root=tmp_path,
        llm_model="local",
        llm_base_url="https://model.invalid/v1",
        llm_api_key="test-private-only",
    )
    with TestClient(create_app(settings=cfg, engine=engine)) as test:
        yield test


def test_competing_workers_one_lease_per_task(sessions, ideas):
    with sessions.begin() as db:
        keys = start_idea_batch(db, uuid4(), ideas)
    barrier = Barrier(8)

    def race(worker):
        with sessions.begin() as db:
            db.connection()
            barrier.wait(timeout=20)
            return claim_step(db, str(worker))

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = [c for c in pool.map(race, range(8)) if c]
    assert len(claims) == 2 and {c.task_id for c in claims} == set(keys)
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(Run).where(Run.status == "running")) == 2


@pytest.mark.parametrize("zero", [True, False])
def test_competing_selection_and_failed_evaluation(engine, sessions, ideas, tmp_path, zero):
    with sessions.begin() as db:
        extra = Idea(title="未确认", description="未确认", fingerprint=fingerprint("未确认"))
        db.add(extra)
        db.flush()
        keys = start_idea_batch(db, uuid4(), [*ideas, extra.id], selection_limit=1)

    async def assess(ctx):
        if ctx.idea == "未确认":
            raise AppError(502, "model_schema", "评估内容缺失")
        return StepResult(
            outcome="skip" if zero else "recommend",
            summary="创意分析",
            data={"evidence": {"quality": 80 if ctx.idea == "黑洞吞噬" else 60}},
        )

    async def run(saver):
        harness = Harness(
            sessions, Settings(_env_file=None, data_root=tmp_path), {"evaluate": assess}
        )
        workers = [Worker(Workflow(harness, saver)) for _ in keys]
        assert all(await asyncio.gather(*(worker.once() for worker in workers)))

    with checkpoints(engine, schema=None) as saver:
        asyncio.run(run(saver))
    barrier = Barrier(4)

    def compete(_):
        with sessions.begin() as db:
            db.connection()
            barrier.wait(timeout=10)
            return allocate(db)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(compete, range(4))) == (0 if zero else 2)
    with sessions() as db:
        tasks = list(db.scalars(select(Task)))
        assert sum(t.admitted_at is not None for t in tasks) == int(not zero)
        assert next(t for t in tasks if t.status == "needs_review").reason == "评估内容缺失"
        assert sum(t.status == "skipped" for t in tasks) == 1 + int(zero)
        if not zero:
            assert "名额" in next(t for t in tasks if t.status == "skipped").reason
            from app.db.models import Game

            assert db.get(Game, next(t.game_id for t in tasks if t.admitted_at)).title == "黑洞吞噬"


def test_settings_secrets_conflicts_and_default_budget(client, tmp_path, ideas):
    url = "/api/system/settings"
    current = client.get(url).json()
    assert current["configured"] and current["model_connection"]
    assert not any(
        s in str(current) for s in ("model.invalid", "test-private-only", "api_key", "db_password")
    )
    options = {
        **current["options"],
        "default_unit": "CNY",
        "price_currency": "CNY",
        "input_per_million": "8",
        "output_per_million": "18",
        "default_budget": "254.1",
        "worker_count": 3,
        "llm_model": "next",
    }
    for invalid in (
        {"llm_base_url": "https://other.invalid"},
        {"llm_api_key": "bad"},
        {"worker_count": 13},
        {"default_unit": "USD"},
    ):
        assert (
            client.post(
                url, json={"revision": current["revision"], "options": {**options, **invalid}}
            ).status_code
            == 422
        )
    body = {"revision": current["revision"], "options": options}
    updated = client.post(url, json=body).json()
    assert updated["revision"] != current["revision"]
    assert client.post(url, json=body).json() == updated
    assert (
        client.post(
            url, json={"revision": current["revision"], "options": current["options"]}
        ).status_code
        == 409
    )
    assert client.get("/api/overview").json()["model"] == "next"
    assert "test-private-only" not in (tmp_path / "settings/runtime.json").read_text("utf8")
    payload = {"batch_id": str(uuid4()), "idea_ids": list(map(str, ideas))}
    started = client.post("/api/batches", json=payload)
    assert started.status_code == 200, started.text
    path = "/api/batches/" + payload["batch_id"]
    item = client.get(path).json()
    assert item["budget"] == "254.1" and item["currency"] == "CNY" and item["remaining"] == "254.1"
    assert item["total"] == 2 and item["admitted"] == 0 and item["counts"] == {"queued": 2}
    assert (
        client.post(
            url, json={"revision": updated["revision"], "options": current["options"]}
        ).status_code
        == 200
    )
    assert client.post("/api/batches", json=payload).json() == started.json()
    assert client.get(path).json()["budget"] == "254.1"
    assert client.get("/api/batches").json()["items"][0]["budget"] == "254.1"
    assert (
        client.post(url, json=body, headers={"Origin": "https://unrelated.invalid"}).status_code
        == 403
    )


def test_budget_change_serialized_never_below_committed_and_idempotent(client, sessions, ideas):
    key = uuid4()
    payload = {
        "batch_id": str(key),
        "budget": "24",
        "currency": "TOK",
        "idea_ids": list(map(str, ideas)),
    }
    api = "/api/batches/" + str(key)
    started = client.post("/api/batches", json=payload).json()
    with sessions.begin() as db:
        for i in range(2):
            claim = claim_step(db, "parallel-" + str(i))
            op = reserve_operation(
                db,
                claim,
                op_key="asset:test",
                provider="images:vendor:model",
                input_hash="3" * 64,
                amount=Decimal(10),
            )
            if i == 0:
                record_operation(db, op.operation_id, status="succeeded", actual_cost=Decimal(7))
    row = client.get(api).json()
    assert (row["remaining"], row["held"], row["spent"], row["pending"]) == ("7", "10", "7", 1)
    assert row["receipts_due"] == 0
    assert client.get("/api/overview").json()["receipts_due"] == 0
    assert not client.get("/api/batches?needs_receipt=true").json()["items"]
    assert len(row["workers"]) == 2 and row["operations"][0]["id"] == str(op.operation_id)
    body = {
        "command_id": str(uuid4()),
        "expected": "24",
        "budget": "16.99",
        "currency": "TOK",
        "reason": "核对余额",
    }
    assert client.post(api + "/budget", json=body).status_code == 409
    body["budget"] = "42"
    change = client.post(api + "/budget", json=body)
    assert change.status_code == 200, change.text
    assert client.post(api + "/budget", json=body).json() == change.json()
    assert client.post(api + "/budget", json={**body, "reason": "different"}).status_code == 409
    assert client.post("/api/batches", json=payload).json() == started
    assert len(client.get(api).json()["adjustments"]) == 1
    ready = Barrier(2)

    def update(value):
        try:
            with sessions.begin() as db:
                db.connection()
                ready.wait(timeout=10)
                adjust(
                    db,
                    key,
                    command_id=uuid4(),
                    expected=Decimal(42),
                    budget=Decimal(value),
                    currency="TOK",
                    reason="提交",
                    resume_waiting=False,
                )
            return True
        except AppError as e:
            assert e.code == "budget_changed"
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(update, [43, 44])) == 1
    assert len(client.get(api).json()["adjustments"]) == 2


def test_budget_top_up_replays_only_unfinished_operations(
    sessions, engine, client, tmp_path, ideas
):
    batch = uuid4()
    with sessions.begin() as db:
        (task_id,) = start_idea_batch(db, batch, ideas[:1], budget=Decimal("6500"), currency="TOK")
    calls = []

    def handle(req):
        calls.append(req.headers["idempotency-key"])
        return sse([{"content": "choice"}])

    gateway = provider(handle)
    gateway.settings.data_root = tmp_path

    async def evaluate(ctx):
        await model_call(ctx, "first", prompt("one", encode(brief(ctx))))
        await model_call(ctx, "large", prompt("two", "A" * 10000))
        return StepResult(outcome="skip", summary="完成", data={"evidence": {"quality": 15}})

    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(
                Harness(sessions, gateway.settings, {"evaluate": evaluate}, gateway=gateway), saver
            )
        )
        assert asyncio.run(worker.once())
        with sessions() as db:
            task = db.get(Task, task_id)
            assert task.status == "needs_review" and task.resume_data["error_code"] == "budget", (
                task.reason
            )
            assert len(calls) == 1 and batch_usage(db, batch) == (10, 0)
        body = {
            "command_id": str(uuid4()),
            "expected": "6500",
            "budget": "20000",
            "currency": "TOK",
            "reason": "补充额度",
            "resume_waiting": True,
        }
        assert client.post(f"/api/batches/{batch}/budget", json=body).json()["resumed"] == [
            str(task_id)
        ]
        assert asyncio.run(worker.once())
    with sessions() as db:
        task = db.get(Task, task_id)
        assert task.status == "skipped" and task.step_no == 1, task.reason
        assert len(set(calls)) == len(calls) == 2 and batch_usage(db, batch) == (20, 0)
        assert db.get(Batch, batch).budget == 20000


def test_batch_operator_check_and_account(client, sessions, ideas, tmp_path):
    ctx, ticket = submitted(sessions, ideas, tmp_path)
    filtered = "/api/batches?needs_receipt=true&limit=1"
    with sessions.begin() as db:
        start_idea_batch(db, uuid4(), ideas[1:])
    due = client.get(filtered).json()
    assert not due["more"] and len(due["items"]) == 1
    assert due["items"][0]["id"] == str(ctx.batch.id)
    assert due["items"][0]["receipts_due"] == 1
    assert client.get("/api/overview").json()["receipts_due"] == 1
    url = "/api/operations/" + str(ticket.id)
    report = client.post(url + "/check", json={}).json()
    assert report["source"] == "unconfirmed"
    data = {
        "provider_id": "inv-1",
        "provider": ticket.provider,
        "input_hash": ticket.input_hash,
        "unit": "TOK",
        "actual_cost": "18",
        "evidence": "账单已核实，第 18 条",
        "outcome": "billed_without_result",
    }
    assert client.post(url + "/account", json={**data, "reply": "bad"}).status_code == 422
    assert client.post(url + "/account", json=data).json()["status"] == "failed"
    assert client.post(url + "/account", json=data).json()["replayed"]
    assert client.get("/api/overview").json()["receipts_due"] == 0
    assert client.get(filtered).json()["items"] == []
    row = client.get(f"/api/batches/{ctx.batch.id}").json()
    assert (
        row["held"] == "0"
        and row["pending"] == 0
        and row["spent"] == "18"
        and not row["operations"]
    )


def test_pool_parallel_budget_isolation_and_resize(engine, sessions, tmp_path, ideas):
    settings = Settings(_env_file=None, worker_count=2, data_root=tmp_path)
    key = uuid4()
    with sessions.begin() as db:
        start_idea_batch(db, key, ideas, budget=Decimal(10), currency="TOK")

    async def exercise(saver):
        stop = asyncio.Event()
        gate = asyncio.Barrier(2)

        async def stage(ctx):
            await gate.wait()
            ticket = await asyncio.to_thread(
                reserve, ctx, "asset:test", "images:test:fixed", "1" * 64, Decimal(7)
            )
            await asyncio.to_thread(settle, ctx, ticket, "submitted")
            await asyncio.sleep(0.5)
            await asyncio.to_thread(
                settle, ctx, ticket, "succeeded", cost=Decimal(6), result={"test": True}
            )
            return StepResult(outcome="skip", summary="通过", data={"evidence": {"quality": 10}})

        pool = WorkerPool(sessions, settings, saver, {"evaluate": stage})
        running = asyncio.create_task(pool.serve(stop))
        try:
            async with asyncio.timeout(20):
                while True:
                    with sessions() as db:
                        states = set(db.scalars(select(Task.status)))
                    if states == {"needs_review", "skipped"}:
                        break
                    await asyncio.sleep(0.12)
                assert capacity(settings) == 2
                original = load_options(settings)
                save_options(
                    sessions,
                    settings,
                    original.revision,
                    original.model_copy(update={"worker_count": 1}),
                )
                while capacity(settings) != 1:
                    await asyncio.sleep(0.1)
                assert active_settings(settings).worker_count == 1
        finally:
            stop.set()
            await asyncio.wait_for(running, 5)
        assert not capacity(settings)

    with checkpoints(engine, schema=None) as saver:
        asyncio.run(exercise(saver))
    with sessions() as db:
        assert batch_usage(db, key) == (6, 0)
        assert db.scalar(select(func.count()).select_from(Operation)) == 1
        assert len(set(db.scalars(select(Run.worker_id)))) == 2
        assert (
            db.scalar(select(Event).where(Event.kind == "step.error")).payload["code"] == "budget"
        )
