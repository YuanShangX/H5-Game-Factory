"""Apply a reviewed source replacement when a development run needs intervention.

This local operator command creates a different, offline editing step. It never
settles, replays or discards an outstanding provider receipt.
"""

import argparse
from pathlib import Path
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.connection import build_engine, session_factory
from app.db.models import Build, Event, Operation, Requirement, Run, Task
from app.db.tasks import _event
from app.errors import AppError
from app.harness.files import checked, fingerprint, sha
from app.harness.project import Project
from app.harness.tools import ReplaceText, Tool


class Patch(Tool):
    req_no: int = Field(gt=0)
    step_no: int = Field(gt=0)
    base_commit: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
    draft_run: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    draft_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    summary: str = Field(min_length=1, max_length=1000)
    replacements: list[ReplaceText] = Field(max_length=20)

    @model_validator(mode="after")
    def validate_source(self):
        if self.draft_run:
            if str(UUID(self.draft_run)) != self.draft_run or not self.draft_digest:
                raise ValueError("接续草稿必须指定原执行和核对后的写入清单摘要")
        elif self.draft_digest or not self.base_commit or not self.replacements:
            raise ValueError("本地修改必须提供基线提交和补丁")
        return self


def draft_files(db: Session, task_id: UUID, patch: Patch) -> dict[str, str]:
    """Only admit the final acknowledged write per path from this failed run."""
    run_id = UUID(patch.draft_run)
    run = db.get(Run, run_id)
    if (
        not run
        or run.task_id != task_id
        or run.status != "error"
        or run.stage != "develop"
        or (run.req_no, run.step_no) != (patch.req_no, patch.step_no)
    ):
        raise AppError(409, "draft_run", "草稿不是当前开发步骤的失败执行")
    receipts = {
        fingerprint(row)
        for row in db.scalars(
            select(Operation.result).where(
                Operation.first_run_id == run_id,
                Operation.provider == "local.git",
                Operation.status == "succeeded",
                Operation.op_key.startswith("source:"),
            )
        )
    }
    files = {}
    for event in db.scalars(
        select(Event)
        .where(Event.run_id == run_id, Event.task_id == task_id, Event.kind == "tool.completed")
        .order_by(Event.seq)
    ):
        if event.payload.get("tool") in ("WriteSource", "ReplaceText"):
            row = event.payload["result"]
            if fingerprint(row) not in receipts:
                raise AppError(409, "draft_receipt", "草稿缺少成功的本地写入回执")
            files[row["path"]] = row["sha256"]
    if not files or fingerprint(files) != patch.draft_digest:
        raise AppError(409, "draft_changed", "草稿写入清单与复核结果不一致")
    return files


def restore_draft(ctx, project: Project, patch: Patch):
    ctx.check()
    with ctx.sessions() as db:
        files = draft_files(db, ctx.claim.task_id, patch)
    source = Project(
        project.directory,
        checked(project.directory, f"work/{ctx.claim.task_id}/{patch.draft_run}"),
        project.limit,
    )
    for path, digest in files.items():
        content = source.read(path)
        if sha(content.encode()) != digest:
            raise AppError(409, "draft_changed", "草稿文件与写入回执不一致，拒绝导入")
        project.write(path, content)
    ctx.emit("source.restored", origin=patch.draft_run, files=files)


def queue_patch(db: Session, task_id: UUID, patch: Patch) -> None:
    task = db.get(Task, task_id, with_for_update=True, populate_existing=True)
    if (
        not task
        or task.stage != "develop"
        or task.status != "needs_review"
        or (task.req_no, task.step_no) != (patch.req_no, patch.step_no)
        or not task.plan_id
        or not task.resume_data.get("asset_run_id")
    ):
        raise AppError(409, "patch_obsolete", "只有当前待复核的开发步骤可接受本地修复")
    saved = task.resume_data
    base = saved.get("repair_commit")
    base_id = (
        saved.get("base_build_id") or db.get(Requirement, (task_id, task.req_no)).base_build_id
    )
    if not base and base_id:
        b = db.get(Build, UUID(str(base_id)))
        if b and b.game_id == task.game_id:
            base = b.git_commit
    if base != patch.base_commit:
        raise AppError(409, "patch_base", "本地修复必须绑定当前待修复源码提交")
    if patch.draft_run:
        draft_files(db, task_id, patch)
    pending = list(
        db.scalars(
            select(Operation).where(
                Operation.task_id == task_id,
                Operation.status.in_(["reserved", "submitted", "unknown"]),
            )
        )
    )
    if any(op.status != "unknown" or not op.op_key.startswith("model:edit:") for op in pending):
        raise AppError(409, "patch_pending", "尚有未核对的其他操作，禁止本地修复")
    data = patch.model_dump()
    task.resume_data = {k: v for k, v in saved.items() if k not in ("new_attempt", "retry_count")}
    task.resume_data = {**task.resume_data, "local_patch": data}
    task.status = "queued"
    task.reason = None
    task.ready_at = func.clock_timestamp()
    task.step_no += 1
    _event(
        db,
        task,
        "repair.local",
        summary=patch.summary,
        patch_digest=fingerprint(data),
        base_commit=base,
        draft_run=patch.draft_run,
        outstanding=[str(op.id) for op in pending],
    )


def main():
    parser = argparse.ArgumentParser(
        description="提交离线修复。只修改指定源码，保留原调用及预留，重跑正常构建和测试。"
    )
    parser.add_argument("task", type=UUID)
    parser.add_argument("patch", type=Path)
    args = parser.parse_args()
    patch = Patch.model_validate_json(args.patch.read_bytes())
    engine = build_engine()
    try:
        with session_factory(engine).begin() as db:
            queue_patch(db, args.task, patch)
        print("已登记本地源码修复，等待 Worker 构建和实测")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
