"""Typed, stage-scoped tools. The model never receives a shell, DB session or project root."""

import asyncio
import json
from collections.abc import Awaitable, Callable

from langchain_core.messages import BaseMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.ai.gateway import ToolCall
from app.errors import AppError
from app.harness.actions import ZERO, model_call, reserve, settle
from app.harness.context import Context
from app.harness.files import atomic_write, checked, fingerprint, sha
from app.harness.project import Project


class Tool(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ListSources(Tool):
    """List editable source files relative to the current game."""


class ReadSource(Tool):
    """Read one UTF-8 source file under src/."""

    path: str = Field(
        min_length=1,
        max_length=200,
        description="Relative path, e.g. src/main.ts. No leading slash or dot.",
    )


class WriteSource(ReadSource):
    """Create or replace one complete UTF-8 source file under src/."""

    content: str = Field(max_length=500000)


class ReplaceText(ReadSource):
    """Replace a unique, exact substring in an existing source file, preserving all other text."""

    before: str = Field(min_length=1, max_length=100000)
    after: str = Field(max_length=200000)


class InspectChanges(Tool):
    """Show the staged diff since the requested baseline."""


class FinishEdit(Tool):
    """Submit the implementation and a short user-facing summary of changes."""

    summary: str = Field(min_length=1, max_length=1000)


class CheckBuild(Tool):
    """Check the bundle with the platform compiler. Does not publish the build."""


Compiler = Callable[[Project], Awaitable[dict]]


class Editor:
    def __init__(self, ctx: Context, project: Project, compiler: Compiler | None = None):
        expected = checked(
            ctx.settings.data_root,
            f"games/{ctx.game_id}/work/{ctx.claim.task_id}/{ctx.claim.run_id}",
        )
        if ctx.claim.stage != "develop" or project.work != expected:
            raise AppError(403, "tool_permission", "当前执行不能操作此工程")
        self.ctx = ctx
        self.project = project
        self.compiler = compiler
        self.tools = (
            ListSources,
            ReadSource,
            WriteSource,
            ReplaceText,
            InspectChanges,
            FinishEdit,
        ) + ((CheckBuild,) if compiler else ())

    async def invoke(self, call: ToolCall, key: str) -> dict:
        await asyncio.to_thread(self.ctx.check)
        spec = next((t for t in self.tools if t.__name__ == call.name), None)
        if spec is None:
            raise AppError(403, "tool_permission", "工具未授权")
        try:
            tool = spec.model_validate(call.args)
        except ValidationError:
            raise AppError(422, "tool_arguments", "工具参数缺失或类型错误") from None
        await asyncio.to_thread(self.ctx.emit, "tool.started", tool=call.name, call_id=call.id)
        if isinstance(tool, CheckBuild) and self.compiler:
            result = await self.compiler(self.project)
        elif isinstance(tool, FinishEdit):
            result = {"summary": tool.summary}
        else:
            result = await asyncio.to_thread(self._file, tool, key)
        await asyncio.to_thread(
            self.ctx.emit,
            "tool.completed",
            tool=call.name,
            call_id=call.id,
            result={
                k: v for k, v in result.items() if k in {"path", "size", "changed", "sha256", "ok"}
            },
        )
        return result

    def replace(self, edit: ReplaceText, key: str) -> dict:
        result = self._file(edit, key)
        if not result["changed"]:
            raise AppError(409, "patch_unchanged", "补丁没有产生实际修改")
        self.ctx.emit("source.patched", **result)
        return result

    def _file(self, tool: Tool, key: str) -> dict:
        project = self.project
        if isinstance(tool, ListSources):
            return {"files": project.files()}
        if isinstance(tool, InspectChanges):
            return {"diff": project.diff()[:40000]}
        if isinstance(tool, (WriteSource, ReplaceText)):
            path = tool.path
            if isinstance(tool, ReplaceText):
                old = project.read(path)
                if old.count(tool.before) != 1:
                    raise AppError(409, "patch_context", "替换源文本必须恰好出现一次")
                content = old.replace(tool.before, tool.after, 1)
            else:
                content = tool.content
            project.validate_write(path, content)
            ticket = reserve(
                self.ctx,
                "source:" + key,
                "local.git",
                fingerprint({"path": path, "content": content}),
            )
            try:
                self.ctx.check()
                result = project.write(path, content)
            except AppError as error:
                if not ticket.prior:
                    settle(self.ctx, ticket, "failed", cost=ZERO, result={"code": error.code})
                raise
            if ticket.prior:
                if ticket.prior["sha256"] != result["sha256"]:
                    raise AppError(409, "source_mismatch", "重放文件摘要不一致")
                return ticket.prior
            settle(self.ctx, ticket, "succeeded", cost=ZERO, result=result)
            return result
        if isinstance(tool, ReadSource):
            return {"path": tool.path, "content": project.read(tool.path)}
        raise AppError(403, "tool_permission", "工具未授权")

    async def run(self, messages: list[BaseMessage], *, entry="src/main.ts") -> dict:
        conversation = list(messages)
        turn = 0
        seen = set()
        while True:
            reply = await model_call(
                self.ctx, f"edit:{turn}", conversation, tools=self.tools, max_tokens=16000
            )
            conversation.append(reply.message())
            if not reply.calls:
                raise AppError(409, "edit_unfinished", "模型未调用提交工具，工程未发布")
            signature = fingerprint([{"name": c.name, "args": c.args} for c in reply.calls])
            if signature in seen:
                raise AppError(409, "edit_stalled", "工具重复执行且没有新进展")
            seen.add(signature)
            for index, call in enumerate(reply.calls):
                try:
                    output = await self.invoke(call, f"{turn}:{index}")
                    if call.name == "FinishEdit":
                        if len(reply.calls) > 1:
                            raise AppError(409, "finish_alone", "请单独调用 FinishEdit")
                        if not (await asyncio.to_thread(self.project.read, entry)).strip():
                            raise AppError(409, "entry_missing", "缺少非空的游戏入口")
                        return await asyncio.to_thread(self.finish, output["summary"])
                    if output.get("changed"):
                        seen.clear()
                except AppError as error:
                    if error.code not in {
                        "invalid_path",
                        "source_permission",
                        "patch_context",
                        "tool_arguments",
                        "missing_source",
                        "source_conflict",
                        "entry_missing",
                        "finish_alone",
                        "source_limit",
                    }:
                        raise
                    output = {"error": error.code, "message": error.message}
                    await asyncio.to_thread(
                        self.ctx.emit, "tool.rejected", tool=call.name, reason=error.message
                    )
                conversation.append(
                    ToolMessage(
                        content=json.dumps(output, ensure_ascii=False, sort_keys=True),
                        tool_call_id=call.id,
                    )
                )
            turn += 1

    def finish(self, summary: str) -> dict:
        self.ctx.check()
        diff = self.project.diff().encode()
        ticket = reserve(self.ctx, f"commit:{self.ctx.claim.run_id}", "local.git", sha(diff))
        commit = self.project.commit()
        target = checked(self.project.directory, f"changes/{self.ctx.claim.run_id}.diff")
        atomic_write(target, diff)
        result = {
            "commit": commit,
            "diff_path": target.relative_to(self.ctx.settings.data_root).as_posix(),
            "diff_digest": sha(diff),
            "summary": summary,
        }
        settle(self.ctx, ticket, "succeeded", cost=ZERO, result=result)
        self.ctx.emit("source.committed", **result)
        return result
