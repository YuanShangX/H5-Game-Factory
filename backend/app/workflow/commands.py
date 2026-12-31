"""Durable, version-bound task commands and ordered event reads."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.gateway import Record
from app.config import Settings
from app.db.models import Build, Command, Event, Requirement, Task
from app.db.operations import failed_actions, replace_failed
from app.db.publication import default_build_id, published_builds
from app.db.tasks import FINAL, _end_run, _event, _needs_reconciliation, set_paused
from app.errors import AppError
from app.production.spec import Blueprint
from app.providers import Revision
from app.runtime import lock_settings_for_read, read_runtime
from app.task_settings import rebind


class Instruction(Record):
    command_id: UUID
    kind: Literal["change", "rollback", "pause", "resume", "approve", "cancel", "resolve"]
    req_no: int = Field(gt=0)
    viewed_build_id: UUID | None = None
    gate_id: UUID | None = None
    text: str = Field(default="", max_length=12000)
    locked: list[str] = Field(default_factory=list, max_length=50)
    plan_id: UUID | None = None
    edited_plan: Blueprint | None = None
    settings_revision: Revision | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.settings_revision and self.kind != "resolve":
            raise ValueError("只有复核重试可选择更新任务配置")
        if (self.plan_id is None) != (self.edited_plan is None) or (
            self.plan_id and self.kind != "change"
        ):
            raise ValueError("编辑方案必须指定原方案并提交修改要求")
        if self.kind in {"change", "resolve"} and not self.text:
            raise ValueError("请填写要求或处理依据")
        if (self.kind == "approve") != (self.gate_id is not None):
            raise ValueError("确认必须绑定当前确认编号")
        if self.kind == "rollback" and self.viewed_build_id is None:
            raise ValueError("请选择回退版本")
        if self.kind not in {"change", "rollback", "resolve"} and (self.text or self.locked):
            raise ValueError("此指令不接受附加内容")
        if any(not item or len(item) > 1000 for item in self.locked):
            raise ValueError("锁定约束无效")
        return self


def _change(db: Session, task: Task, command: Instruction):
    previous = db.get(Requirement, (task.id, task.req_no))
    paused = task.status == "paused"
    if task.active_run_id:
        _end_run(db, task, "obsolete")
    base = command.viewed_build_id
    if base is None:
        builds = db.scalars(published_builds().where(Build.game_id == task.game_id)).all()
        base = default_build_id(previous, builds)
    task.req_no += 1
    task.step_no += 1
    old_plan = task.plan_id or task.resume_data.get("base_plan_id")
    # A paused or queued manual edit may have no frozen Plan yet. In that case
    # its validated fields are the input to the next design, not its final output.
    same_draft = task.stage == "plan" and previous.base_build_id == base
    pending = task.resume_data.get("edited_plan") if same_draft and not task.plan_id else None
    task.plan_id = None
    task.candidate_build_id = None
    task.stage = "plan" if task.admitted_at else "evaluate"
    task.ready_at = func.clock_timestamp()
    waiting = _needs_reconciliation(db, task.id)
    goal = "needs_review" if waiting else "queued"
    reason = "请先核对在途调用" if waiting else None
    task.reason = "用户暂停" if paused else reason
    task.status = "paused" if paused else goal
    task.resume_data = {"paused_from": goal, "paused_reason": reason} if paused else {}
    if command.kind == "rollback":
        task.resume_data = {**task.resume_data, "rollback": True}
    elif old_plan and (not base or command.edited_plan or same_draft):
        task.resume_data = {**task.resume_data, "base_plan_id": str(old_plan)}
    if command.edited_plan:
        task.resume_data = {**task.resume_data, "edited_plan": command.edited_plan.model_dump()}
    elif pending and command.kind == "change":
        task.resume_data = {**task.resume_data, "edited_plan": pending, "replan_after_edit": True}
    db.add(
        Requirement(
            task_id=task.id,
            game_id=task.game_id,
            req_no=task.req_no,
            base_build_id=base,
            user_text=command.text or "恢复选定版本，保留原有玩法和素材",
            constraints_json=list(dict.fromkeys([*previous.constraints_json, *command.locked])),
        )
    )


def send_command(
    db: Session, task_id: UUID, command: Instruction, *, base: Settings | None = None
) -> dict:
    if command.settings_revision:
        lock_settings_for_read(db)
    task = db.get(Task, task_id, with_for_update=True, populate_existing=True)
    if not task:
        raise AppError(404, "task_missing", "任务不存在")
    kind = command.kind
    body = command.model_dump(mode="json", exclude={"kind", "command_id"})
    if not command.settings_revision:
        body.pop("settings_revision")  # Keep pre-upgrade command retries idempotent.
    if kind in {"pause", "resume"}:
        body = {k: body[k] for k in ("req_no", "viewed_build_id")}
    existing = db.get(Command, (task_id, command.command_id))
    if existing:
        if existing.kind != kind or existing.payload != body:
            raise AppError(409, "command_conflict", "此指令编号已用于另一条指令")
        return existing.receipt
    error = None
    if task.req_no != command.req_no:
        error = "当前需求版本已更新，请刷新后重试"
    elif task.status in FINAL:
        error = "任务已结束，请从对应版本创建新任务"
    elif command.edited_plan and (command.plan_id != task.plan_id or not task.admitted_at):
        error = "策划已更新，请刷新后再编辑"
    elif command.viewed_build_id and not db.scalar(
        published_builds().where(Build.id == command.viewed_build_id, Build.game_id == task.game_id)
    ):
        error = "指定构建不能作为此游戏的基线"
    elif kind in {"pause", "resume"}:
        return set_paused(
            db,
            task_id,
            command.command_id,
            command.req_no,
            paused=kind == "pause",
            viewed_build_id=command.viewed_build_id,
        )
    elif kind in {"change", "rollback"}:
        with db.no_autoflush:
            _change(db, task, command)
    elif kind == "cancel":
        if task.active_run_id:
            _end_run(db, task, "obsolete")
        task.status = "cancelled"
        task.reason = "用户取消"
        task.resume_data = {}
    elif kind == "approve":
        saved = task.resume_data
        if (
            task.status != "waiting_approval"
            or str(command.gate_id) != saved.get("gate_id")
            or saved.get("gate_step") != task.step_no
        ):
            error = "确认已失效或已处理"
        else:
            task.resume_data = {**saved, "approved": str(command.command_id)}
            task.status = "queued"
            task.ready_at = func.clock_timestamp()
            task.reason = None
    elif kind == "resolve":
        if task.status != "needs_review":
            error = "任务当前不需要复核"
        elif _needs_reconciliation(db, task.id):
            error = "仍有未确认的调用，不能重发"
        else:
            if command.settings_revision:
                if base is None:
                    raise AppError(503, "settings_missing", "无法读取当前设置")
                runtime = read_runtime(base)
                runtime.check(command.settings_revision)
                if not runtime.book.settings(base).model_configured:
                    raise AppError(409, "model_unconfigured", "请先在系统设置中配置并启用文本模型")
                rebind(db, task, runtime.book)
                _event(
                    db,
                    task,
                    "task.settings_changed",
                    summary="已按复核指令更新本任务的模型与运行配置",
                )
            saved = task.resume_data
            if not saved.get("gate_thread"):
                failed = failed_actions(db, task)
                if failed:
                    saved = replace_failed(saved, failed)
                elif saved.get("new_attempt"):
                    task.step_no += 1
            task.resume_data = {
                k: v
                for k, v in saved.items()
                if k
                not in {
                    "new_attempt",
                    "retry_count",
                    "receipt_wait",
                    "error_code",
                    "invalid_action",
                }
            }
            task.status = "queued"
            task.ready_at = func.clock_timestamp()
            task.reason = None
    status = "rejected" if error else "applied"
    receipt = {
        "command_id": str(command.command_id),
        "status": status,
        "task_status": task.status,
        "req_no": task.req_no,
        "reason": error,
        "viewed_build_id": body["viewed_build_id"],
    }
    db.add(
        Command(
            task_id=task_id,
            command_id=command.command_id,
            kind=kind,
            payload=body,
            status=status,
            receipt=receipt,
        )
    )
    _event(
        db,
        task,
        "command." + status,
        command_id=str(command.command_id),
        command=kind,
        status=task.status,
        reason=error,
    )
    db.flush()
    return receipt


def watch(
    db: Session, task_id: UUID, after: int, limit: int = 200, *, run_id: UUID | None = None
) -> list[dict]:
    if after < 0 or not 1 <= limit <= 500:
        raise AppError(422, "invalid_range", "事件序号或页大小无效")
    events = select(Event).where(Event.task_id == task_id, Event.seq > after)
    if run_id is not None:
        # Preserve the task cursor even when other attempts' events interleave.
        events = events.where(Event.run_id == run_id)
    return [
        {
            "seq": e.seq,
            "task_id": str(task_id),
            "run_id": str(e.run_id) if e.run_id else None,
            "kind": e.kind,
            "payload": e.payload,
            "created_at": e.created_at.isoformat(),
        }
        for e in db.scalars(events.order_by(Event.seq).limit(limit))
    ]
