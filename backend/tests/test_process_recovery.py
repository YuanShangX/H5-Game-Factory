"""C04. End a real worker process after a local HTTP fixture accepts its request."""

import asyncio
import json
import multiprocessing
import shutil
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event as Signal
from threading import Thread
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.ai.gateway import Reply, prompt
from app.config import Settings
from app.db.connection import build_engine, session_factory
from app.db.models import Event, Operation, Run, Task
from app.db.tasks import start_idea_batch
from app.harness.actions import model_call
from app.harness.context import Harness, StepResult
from app.harness.receipts import Receipt
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.reconciliation import recover_receipts
from app.workflow.worker import Worker


async def _selection(ctx):
    answer = await model_call(ctx, "selection", prompt("test rules", "test request"))
    assert answer.text == "original response"
    return StepResult(outcome="skip", summary=answer.text, data={"evidence": {"quality": 14}})


def _worker_process(url, folder, base, transport, *, restart=False):
    # Connect only to the isolated test schema and the loopback HTTP fixture.
    assert "search_path=h5_test_" in url.query["options"]
    assert base.startswith("http://127.0.0.1:")
    engine = build_engine(url)
    settings = Settings(
        _env_file=None,
        data_root=folder,
        # A new process can have different defaults. Recovery needs the original
        # encrypted snapshot for both lookup and replay of an accepted request.
        llm_base_url=base + "/changed" if restart else base,
        llm_model="replacement" if restart else "test",
        llm_api_key="other-key" if restart else "process-test",
        llm_receipt_path="other/" if restart else "receipts/",
        llm_transport=transport,
        llm_timeout=45,
    )
    try:
        sessions = session_factory(engine)
        with checkpoints(engine, schema=None) as saver:
            worker = Worker(Workflow(Harness(sessions, settings, {"evaluate": _selection}), saver))
            if restart:
                # The first GET reports 'in progress'. No POST and no claim are allowed.
                assert not asyncio.run(worker.once())
                with sessions() as db:
                    task = db.scalars(select(Task)).one()
                    assert task.status == "needs_review" and not task.active_run_id
                    assert db.scalars(select(Operation)).one().reserved_cost > 0
                asyncio.run(recover_receipts(sessions, settings))
            assert asyncio.run(worker.once())
            assert not asyncio.run(worker.once())
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "transport",
    [
        "httpx",
        pytest.param(
            "curl",
            marks=pytest.mark.skipif(not shutil.which("curl"), reason="system curl unavailable"),
        ),
    ],
)
def test_worker_process_dies_between_post_and_receipt(
    engine, sessions, ideas, tmp_path, monkeypatch, transport
):
    # Local providers must remain reachable even with a machine-wide HTTP proxy.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    accepted = Signal()
    release = Signal()
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["stream"] and body["model"] == "test"
            assert self.path == "/v1/chat/completions"
            key = UUID(self.headers["idempotency-key"])
            requests.append(("POST", key))
            accepted.set()
            release.wait(45)

        def do_GET(self):
            key = requests[0][1]
            assert self.path == f"/v1/receipts/{key}"
            assert self.headers["authorization"] == "Bearer process-test"
            requests.append(("GET", key))
            if len(requests) == 2:
                self.send_response(202)
                self.end_headers()
                return
            answer = Receipt(
                operation_id=key,
                provider_id="invoice-1",
                reply=Reply(
                    model="test",
                    provider_id="invoice-1",
                    calls=[],
                    text="original response",
                    input_tokens=13,
                    output_tokens=3,
                ),
            )
            content = answer.model_dump_json().encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with sessions.begin() as db:
        (task_id,) = start_idea_batch(db, uuid4(), ideas[:1])
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}/v1"
        spawn = multiprocessing.get_context("spawn")
        args = (engine.url, tmp_path, base, transport)
        first = spawn.Process(target=_worker_process, args=args)
        second = spawn.Process(target=_worker_process, args=args, kwargs={"restart": True})
        try:
            first.start()
            for _ in range(200):
                if accepted.wait(0.2) or not first.is_alive():
                    break
            if not accepted.is_set():
                with sessions() as db:
                    task = db.get(Task, task_id)
                    raise AssertionError(
                        (
                            first.exitcode,
                            task.status,
                            task.reason,
                            list(db.scalars(select(Event.kind))),
                        )
                    )
            with sessions() as db:
                op = db.scalars(select(Operation)).one()
                assert op.status == "submitted" and op.actual_cost is None
                assert requests == [("POST", op.id)]
            first.kill()
            first.join(timeout=10)
            assert first.exitcode not in (None, 0)
            release.set()
            assert not (tmp_path / f"receipts/{op.id}.json").exists()
            with sessions.begin() as db:
                db.get(Task, task_id).lease_until = datetime.now(UTC) - timedelta(seconds=1)
            second.start()
            second.join(timeout=50)
            assert second.exitcode == 0
        finally:
            release.set()
            for process in (first, second):
                if process.is_alive():
                    process.kill()
                    process.join(timeout=10)
                process.close()
            server.shutdown()
            thread.join(timeout=5)
    assert requests == [("POST", op.id), ("GET", op.id), ("GET", op.id)]
    with sessions() as db:
        billed = db.scalars(select(Operation)).one()
        assert billed.id == op.id and billed.actual_cost == 16 and billed.reserved_cost == 0
        assert db.get(Run, op.first_run_id).status == "expired"
        assert db.get(Task, task_id).status == "skipped"
        events = list(db.scalars(select(Event.kind).order_by(Event.seq)))
        assert events.count("operation.submitted") == events.count("operation.succeeded") == 1
        assert events.index("step.expired") < events.index("operation.succeeded")
