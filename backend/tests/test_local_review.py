"""Manual intervention must not replay an uncertain edit or settle its charge."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.ai.gateway import ToolCall, prompt
from app.ai.transport import connection_failure
from app.config import Settings
from app.db.models import Build, Operation, Task
from app.db.tasks import _needs_reconciliation, start_idea_batch
from app.errors import AppError
from app.harness.actions import model_call
from app.harness.context import Context, Harness
from app.harness.files import fingerprint, sha
from app.harness.tools import Editor, ReplaceText
from app.production import handlers
from app.production.planning import freeze
from app.production.spec import Blueprint
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.local_patch import Patch, queue_patch
from app.workflow.worker import Worker
from tests.test_gateway import provider
from tests.test_harness import claimed
from tests.test_planning import specimen
from tests.test_trials import JS


@pytest.mark.parametrize(
    "status,expected",
    [(5, "failed"), (6, "failed"), (7, "failed"), (60, "failed"), (28, "unknown"), (56, "unknown")],
)
def test_only_proven_preconnect_failure_is_unbilled(sessions, ideas, status, expected):
    claim = claimed(sessions, ideas)

    def reject(request):
        raise connection_failure(status)

    gateway = provider(reject)
    ctx = Context.load(sessions, gateway.settings, claim, gateway)
    with pytest.raises(AppError):
        asyncio.run(model_call(ctx, "edit:1", prompt("editor", "patch")))
    with sessions() as db:
        op = db.scalar(select(Operation))
        assert op.status == expected, op.result
        assert (op.reserved_cost > 0) == (expected == "unknown")
        assert (op.actual_cost is None) == (expected == "unknown")


def test_reviewed_offline_edit_is_bound_to_commit_and_keeps_reservation(
    sessions, engine, ideas, tmp_path, monkeypatch
):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        t = db.get(Task, key)
        t.admitted_at = datetime.now(UTC)
        t.stage = "plan"

    async def design(ctx):
        return freeze(ctx, Blueprint.model_validate(specimen()))

    async def initial(self, messages):
        self.project.write("src/main.ts", JS + 'throw new Error("fault");')
        return self.finish("启动故障")

    calls = []

    def reject(request):
        calls.append(request)
        raise connection_failure(56)

    gateway = provider(reject)
    settings = Settings(_env_file=None, data_root=tmp_path)
    with checkpoints(engine, schema=None) as saver:
        w = Worker(
            Workflow(
                Harness(sessions, settings, {**handlers(), "plan": design}, gateway=gateway), saver
            )
        )
        with monkeypatch.context() as m:
            m.setattr(Editor, "run", initial)
            for _ in range(3):
                assert asyncio.run(w.once())
        assert asyncio.run(w.once())
        with sessions.begin() as db:
            task = db.get(Task, key)
            assert task.status == "needs_review" and len(calls) == 1, task.reason
            commit = task.resume_data["repair_commit"]
            error = task.resume_data["repair"][0]
            assert "./game.js:" in error and "127.0.0.1" not in error, error
            patch = Patch(
                req_no=task.req_no,
                step_no=task.step_no,
                base_commit=commit,
                summary="移除启动故障",
                replacements=[
                    ReplaceText(path="src/main.ts", before='throw new Error("fault");', after="")
                ],
            )
            with pytest.raises(AppError, match="源码提交"):
                queue_patch(db, key, patch.model_copy(update={"base_commit": "0" * 40}))
            queue_patch(db, key, patch)
        with sessions.begin() as db, pytest.raises(AppError, match="待复核"):
            queue_patch(db, key, patch)
        assert asyncio.run(w.once())
    with sessions() as db:
        task = db.get(Task, key)
        assert (
            task.stage == "test"
            and task.status == "queued"
            and not task.resume_data.get("local_patch")
        ), task.reason
        op = db.scalar(select(Operation).where(Operation.op_key == "model:edit:0"))
        assert op.status == "unknown" and op.reserved_cost > 0 and op.actual_cost is None
        assert len(calls) == 1 and db.get(Build, task.candidate_build_id).git_commit != commit


@pytest.mark.parametrize("tamper", [False, True])
def test_recover_only_receipted_draft_content(
    sessions, engine, ideas, tmp_path, monkeypatch, tamper
):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        task = db.get(Task, key)
        task.admitted_at = datetime.now(UTC)
        task.stage = "plan"

    async def design(ctx):
        return freeze(ctx, Blueprint.model_validate(specimen()))

    async def interrupt(self, messages):
        await self.invoke(
            ToolCall(id="write", name="WriteSource", args={"path": "src/main.ts", "content": JS}),
            "7:0",
        )
        await model_call(self.ctx, "edit:8", prompt("editor", "review"))

    calls = []

    def unavailable(request):
        calls.append(request)
        raise connection_failure(56)

    gateway = provider(unavailable)
    settings = Settings(_env_file=None, data_root=tmp_path)
    monkeypatch.setattr(Editor, "run", interrupt)
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(
                Harness(sessions, settings, {**handlers(), "plan": design}, gateway=gateway), saver
            )
        )
        for _ in range(3):
            assert asyncio.run(worker.once())
        with sessions.begin() as db:
            task = db.get(Task, key)
            assert task.status == "needs_review" and _needs_reconciliation(db, key)
            operation = db.scalar(select(Operation).where(Operation.status == "unknown"))
            draft = str(operation.first_run_id)
            patch = Patch(
                req_no=task.req_no,
                step_no=task.step_no,
                draft_run=draft,
                draft_digest=fingerprint({"src/main.ts": sha(JS.encode())}),
                summary="人工复核源码",
                replacements=[],
            )
            for change in [{"draft_digest": "0" * 64}, {"draft_run": str(uuid4())}]:
                with pytest.raises(AppError):
                    queue_patch(db, key, patch.model_copy(update=change))
            queue_patch(db, key, patch)
            path = tmp_path / "games" / str(task.game_id) / "work" / str(task.id) / draft / "src"
            (path / "unsigned.ts").write_text("unaudited")
            if tamper:
                (path / "main.ts").write_text("changed")
        assert asyncio.run(worker.once())
    with sessions() as db:
        t = db.get(Task, key)
        if tamper:
            assert t.status == "needs_review" and "不一致" in t.reason and not t.candidate_build_id
        else:
            assert t.stage == "test" and t.status == "queued", t.reason
            version = db.get(Build, t.candidate_build_id)
            work = path.parent.parent / str(version.run_id) / "src"
            assert (work / "main.ts").read_text() == JS and not (work / "unsigned.ts").exists()
        assert not _needs_reconciliation(db, key)
        op = db.get(Operation, operation.id)
        assert (
            len(calls) == 1
            and op.status == "unknown"
            and op.reserved_cost > 0
            and op.actual_cost is None
        )
