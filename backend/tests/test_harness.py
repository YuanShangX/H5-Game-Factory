"""Private Git worktrees, server-only evidence and guarded provider operations."""

import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.ai.gateway import ToolCall, prompt
from app.config import Settings, get_settings
from app.db.models import Event, Operation, Task
from app.db.tasks import claim_step, set_paused, start_idea_batch
from app.errors import AppError
from app.harness.actions import model_call
from app.harness.context import Context, Harness, Obsolete, StepResult
from app.harness.files import atomic_write, checked
from app.harness.project import Project, compare
from app.harness.tools import Editor
from app.runtime import active_settings
from tests.test_gateway import provider, sse


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "foo/../../p",
        "/escape",
        "C:/drive",
        "..\\x",
        "\\server",
        "src/.git/HEAD",
        "src/NUL.txt",
        "src/main.ts:data",
        "src/COM1",
        "src/abc.",
        "src//file",
        "src/node_modules/code.js",
    ],
)
def test_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(AppError):
        checked(tmp_path, name)


def test_hardlinks_and_immutable_publication(tmp_path):
    file = tmp_path / "origin.txt"
    atomic_write(file, b"first")
    with pytest.raises(FileExistsError):
        atomic_write(file, b"second")
    (tmp_path / "link.txt").hardlink_to(file)
    with pytest.raises(AppError):
        checked(tmp_path, "link.txt")
    assert file.read_bytes() == b"first"


def test_versions_diff_and_rollback_preserve_all_worktrees(tmp_path):
    game, task, run = uuid4(), uuid4(), uuid4()
    one = Project.create(tmp_path, game, task, run, None)
    with pytest.raises(AppError):
        Project.create(tmp_path, game, task, run, None)
    with pytest.raises(AppError):
        one.write("outside.ts", "bad")
    with pytest.raises(AppError):
        one.write("src/run.cmd", "bad")
    one.write("src/main.ts", "const speed = 2;\n")
    first = one.commit()
    two = Project.create(tmp_path, game, task, uuid4(), first)
    two.write("src/main.ts", "const speed = 3;\n")
    second = two.commit()
    restore = Project.create(tmp_path, game, task, uuid4(), first)
    assert restore.read("src/main.ts") == one.read("src/main.ts") != ""
    assert two.read("src/main.ts") != one.read("src/main.ts")
    assert "+const speed = 3;" in compare(tmp_path, game, first, second)
    with pytest.raises(AppError):
        Project.create(tmp_path, game, task, uuid4(), "--bad")


def claimed(sessions, ideas, stage="develop"):
    with sessions.begin() as db:
        (task_id,) = start_idea_batch(db, uuid4(), ideas[:1])
        db.get(Task, task_id).stage = stage
        db.flush()
        return claim_step(db, "harness-test", 500)


def test_step_authority_and_tool_stage(sessions, ideas, tmp_path):
    claim = claimed(sessions, ideas)
    settings = Settings(_env_file=None, data_root=tmp_path)
    ctx = Context.load(sessions, settings, claim)
    project = ctx.checkout()
    editor = Editor(ctx, project)

    def tool(name, **kwargs):
        return asyncio.run(
            editor.invoke(ToolCall(id=uuid4().hex, name=name, args=kwargs), uuid4().hex)
        )

    with pytest.raises(AppError, match="授权"):
        tool("Shell")
    with pytest.raises(AppError, match="类型"):
        tool("WriteSource", path="src/a.ts", content=33)
    with pytest.raises(AppError, match="相对路径"):
        tool("WriteSource", path="../danger.ts", content="bad")
    with sessions.begin() as db:
        assert db.scalar(select(Operation)) is None
    tool("WriteSource", path="src/main.ts", content="let a = 5;")
    tool("ReplaceText", path="src/main.ts", before="a = 5", after="a = 9")
    assert tool("ReadSource", path="src/main.ts")["content"] == "let a = 9;"
    with sessions.begin() as db:
        set_paused(db, claim.task_id, uuid4(), 1, paused=True)
    with pytest.raises(Obsolete):
        tool("WriteSource", path="src/main.ts", content="bad")
    assert project.read("src/main.ts") == "let a = 9;"
    other = Context.load(sessions, settings, claimed(sessions, ideas, "plan"))
    with pytest.raises(AppError):
        other.checkout()


def test_model_result_replay_conflict_and_unknown(sessions, ideas, tmp_path):
    calls = []

    def handler(req):
        calls.append(req)
        return sse([{"content": "result"}])

    claim = claimed(sessions, ideas)
    gateway = provider(handler)
    gateway.settings.data_root = tmp_path
    ctx = Context.load(sessions, gateway.settings, claim, gateway)

    def submit(text):
        return asyncio.run(model_call(ctx, "decision", prompt("rules", text)))

    assert submit("first") == submit("first")
    with pytest.raises(AppError, match="不同输入"):
        submit("second")
    assert len(calls) == 1
    with sessions.begin() as db:
        op = db.scalar(select(Operation))
        assert op.actual_cost == 10 and op.reserved_cost == 0
        assert str(op.id) == calls[0].headers["idempotency-key"]
        op.status = "unknown"
    with pytest.raises(AppError, match="禁止重复"):
        submit("first")
    assert len(calls) == 1


@pytest.mark.skipif(os.getenv("H5_LIVE_MODEL") != "1", reason="opt-in provider calls")
def test_live_agent_edits_and_commits_a_private_project(sessions, ideas, tmp_path):
    settings = active_settings(get_settings()).model_copy(update={"data_root": tmp_path})
    claim = claimed(sessions, ideas)
    name = "v" + uuid4().hex[:10]

    async def implement(ctx):
        editor = Editor(ctx, ctx.checkout())
        info = await editor.run(
            prompt(
                "Use WriteSource then separately FinishEdit. Do not output prose.",
                f"Write src/main.ts containing only a TypeScript export const {name} = 53; then submit.",
            )
        )
        assert name in editor.project.read("src/main.ts")
        return StepResult(outcome="edited", summary=info["summary"], data=info)

    result = asyncio.run(Harness(sessions, settings, {"develop": implement}).run_step(claim))
    assert len(result.data["commit"]) == 40
    assert name in (tmp_path / result.data["diff_path"]).read_text(encoding="utf8")
    with sessions.begin() as db:
        assert db.scalar(select(Event).where(Event.kind == "source.committed"))
        statuses = list(db.execute(select(Operation.op_key, Operation.status)))
        assert statuses and all(status == "succeeded" for _, status in statuses), statuses
        assert any(key.startswith("source:") for key, _ in statuses)
        assert any(key.startswith("commit:") for key, _ in statuses)
        assert all(
            op.actual_cost > 0
            for op in db.scalars(select(Operation).where(Operation.op_key.like("model:%")))
        )
