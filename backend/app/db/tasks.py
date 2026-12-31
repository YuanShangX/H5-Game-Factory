"""Short queue transactions. Callers own session.begin() and commit before running tools."""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import Text, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import Batch, Command, Event, Game, Idea, Operation, Requirement, Run, Task

FINAL = frozenset({"delivered", "skipped", "shelved", "failed", "cancelled"})


@dataclass(frozen=True)
class Claim:
    task_id: UUID
    run_id: UUID
    req_no: int
    step_no: int
    stage: str
    phase: str
    thread_id: str


def _event(session: Session, task: Task, kind: str, *, run_id: UUID | None = None, **data) -> None:
    task.event_seq += 1
    session.add(
        Event(
            task_id=task.id,
            seq=task.event_seq,
            run_id=run_id,
            kind=kind,
            payload={"req_no": task.req_no, "step_no": task.step_no, "stage": task.stage, **data},
        )
    )


def start_idea_batch(
    session: Session,
    batch_id: UUID,
    idea_ids: Sequence[UUID],
    *,
    mode: str = "interactive",
    gates: Sequence[str] = (),
    selection_limit: int | None = None,
    budget: Decimal | None = None,
    currency: str | None = None,
    default_fields: frozenset[str] = frozenset(),
) -> list[UUID]:
    """Create one new game per idea, or return the original tasks on a request retry."""
    if not idea_ids:
        raise ValueError("至少选择一个创意")
    if len(set(idea_ids)) != len(idea_ids):
        raise ValueError("同一批次不能重复选择同一创意")
    if (
        mode not in {"interactive", "automatic", "staged"}
        or (mode == "staged") != bool(gates)
        or set(gates) - {"plan", "test", "judge"}
    ):
        raise ValueError("任务模式或确认节点无效")
    if selection_limit is not None and selection_limit < 1:
        raise ValueError("选题名额必须大于零")
    if budget is not None and (
        not currency
        or not budget.is_finite()
        or budget < 0
        or budget >= 10**12
        or budget != budget.quantize(Decimal("0.000001"))
    ):
        raise ValueError("预算或计费单位无效")
    request = {
        "ideas": [str(item) for item in idea_ids],
        "mode": mode,
        "gates": list(gates),
        "selection_limit": selection_limit,
        "budget": str(budget.normalize()) if budget is not None else None,
        "currency": currency,
    }
    for name in default_fields:
        request[name] = {"default": True}
    request_hash = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    descriptions = {
        idea.id: idea for idea in session.scalars(select(Idea).where(Idea.id.in_(idea_ids)))
    }
    if set(idea_ids) - descriptions.keys():
        raise ValueError("选择的创意不存在")
    new_id = session.scalar(
        insert(Batch)
        .values(
            id=batch_id,
            request_hash=request_hash,
            mode=mode,
            gates=list(gates),
            selection_limit=selection_limit,
            budget=budget,
            currency=currency,
        )
        .on_conflict_do_nothing(index_elements=[Batch.id])
        .returning(Batch.id)
    )
    if new_id is None:
        original = session.scalar(select(Batch.request_hash).where(Batch.id == batch_id))
        if original != request_hash:
            raise ValueError("该批次编号已对应其他请求")
    else:
        games = [Game(idea_id=key, title=descriptions[key].title) for key in idea_ids]
        session.add_all(games)
        session.flush()
        tasks = [Task(game_id=game.id, batch_id=batch_id) for game in games]
        session.add_all(tasks)
        # The reverse FK from task to first requirement is checked at commit.
        session.flush()
        for game, task in zip(games, tasks, strict=True):
            session.add(
                Requirement(
                    task_id=task.id,
                    game_id=game.id,
                    req_no=1,
                    user_text=descriptions[game.idea_id].description,
                )
            )
            _event(session, task, "task.created", game_id=str(game.id), idea_id=str(game.idea_id))
        session.flush()
    return list(session.scalars(select(Task.id).where(Task.batch_id == batch_id).order_by(Task.id)))


def claim_step(
    session: Session,
    worker_id: str,
    lease_seconds: int = 60,
    *,
    stages: Sequence[str] | None = None,
    task_id: UUID | None = None,
) -> Claim | None:
    if lease_seconds <= 0 or not worker_id.strip():
        raise ValueError("领取任务需要 Worker 编号和正数租约")
    query = select(Task).where(Task.status == "queued", Task.ready_at <= func.statement_timestamp())
    if task_id:
        query = query.where(Task.id == task_id)
    if stages is not None:
        query = query.where(Task.stage.in_(stages) | Task.resume_data.has_key("approved"))
    task = session.scalar(
        query.order_by(Task.ready_at, Task.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if task is None:
        return None
    run_id = uuid4()
    if task.resume_data.get("prompt_step") != task.step_no:
        # A later increase in spending authority must not change inputs of
        # already settled operations when replaying this logical step.
        cap = session.scalar(select(Batch.budget).where(Batch.id == task.batch_id))
        task.resume_data = {
            **{k: v for k, v in task.resume_data.items() if k != "replacement_keys"},
            "prompt_step": task.step_no,
            "prompt_budget": str(cap) if cap is not None else None,
        }
    thread_id = task.resume_data.get("gate_thread") or str(run_id)
    session.add(
        Run(
            id=run_id,
            task_id=task.id,
            req_no=task.req_no,
            step_no=task.step_no,
            stage=task.stage,
            phase=task.phase,
            worker_id=worker_id,
            thread_id=thread_id,
        )
    )
    session.flush()
    task.status = "running"
    task.active_run_id = run_id
    task.lease_until = func.clock_timestamp() + timedelta(seconds=lease_seconds)
    _event(session, task, "step.started", run_id=run_id, worker_id=worker_id)
    session.flush()
    return Claim(task.id, run_id, task.req_no, task.step_no, task.stage, task.phase, thread_id)


def renew_lease(session: Session, claim: Claim, lease_seconds: int = 60) -> bool:
    if lease_seconds <= 0:
        raise ValueError("租约秒数必须大于零")
    stmt = (
        update(Task)
        .where(
            Task.id == claim.task_id,
            Task.status == "running",
            Task.active_run_id == claim.run_id,
            Task.req_no == claim.req_no,
            Task.step_no == claim.step_no,
            Task.lease_until > func.clock_timestamp(),
        )
        .values(lease_until=func.clock_timestamp() + timedelta(seconds=lease_seconds))
        .returning(Task.id)
    )
    return session.scalar(stmt) is not None


def _end_run(session: Session, task: Task, status: str) -> None:
    # A status change and clearing both lease fields form one constrained UPDATE.
    # Preserve checkpoint/result fields assigned to the run in this transaction.
    with session.no_autoflush:
        run = session.get(Run, task.active_run_id)
    if run is None or run.status != "running":
        raise RuntimeError("任务与执行状态不一致")
    run.status = status
    run.finished_at = func.clock_timestamp()
    task.active_run_id = None
    task.lease_until = None


def _needs_reconciliation(session: Session, task_id: UUID) -> bool:
    # Explicit local recovery separates the abandoned edit from future work.
    # Its reservation still counts against the budget until a real receipt arrives.
    recovered = (
        select(Event.seq)
        .where(
            Event.task_id == task_id,
            Event.kind == "repair.local",
            Event.payload["outstanding"].has_key(Operation.id.cast(Text)),
        )
        .correlate(Operation)
    )
    unknown = select(Operation.id).where(
        Operation.task_id == task_id,
        Operation.status.in_(("reserved", "submitted", "unknown")),
        ~(
            (Operation.status == "unknown")
            & Operation.op_key.startswith("model:edit:")
            & recovered.exists()
        ),
    )
    return bool(session.scalar(select(unknown.exists())))


def recover_expired(session: Session) -> UUID | None:
    """Reclaim one lease. Do not resubmit unresolved operations or interrupted approvals."""
    task = session.scalar(
        select(Task)
        .where(Task.status == "running", Task.lease_until <= func.clock_timestamp())
        .order_by(Task.lease_until, Task.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if task is None:
        return None
    run_id = task.active_run_id
    needs_review = _needs_reconciliation(session, task.id) or bool(
        task.resume_data.get("gate_thread")
    )
    _end_run(session, task, "expired")
    task.status = "needs_review" if needs_review else "queued"
    if needs_review and not task.resume_data.get("gate_thread"):
        task.resume_data = {**task.resume_data, "receipt_wait": task.step_no}
    task.reason = "需核对在途操作或确认检查点" if needs_review else None
    task.ready_at = func.clock_timestamp()
    _event(session, task, "step.expired", run_id=run_id, status=task.status)
    session.flush()
    return task.id


def set_paused(
    session: Session,
    task_id: UUID,
    command_id: UUID,
    req_no: int,
    *,
    paused: bool,
    viewed_build_id: UUID | None = None,
) -> dict:
    """Save the original receipt before accepting retries, including after a requirement change."""
    task = session.scalar(
        select(Task)
        .where(Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise ValueError("任务不存在")
    kind = "pause" if paused else "resume"
    payload = {
        "req_no": req_no,
        "viewed_build_id": str(viewed_build_id) if viewed_build_id else None,
    }
    previous = session.get(Command, (task.id, command_id))
    if previous is not None:
        if previous.kind != kind or previous.payload != payload:
            raise ValueError("该指令编号已对应其他请求")
        return previous.receipt

    error = None
    if task.req_no != req_no:
        error = "需求版本已更新"
    elif paused and task.status in {
        "running",
        "queued",
        "waiting_selection",
        "waiting_approval",
        "needs_review",
    }:
        prior = task.status
        if prior == "running":
            _end_run(session, task, "obsolete")
        task.resume_data = {**task.resume_data, "paused_from": prior, "paused_reason": task.reason}
        task.status = "paused"
        task.reason = "用户暂停"
    elif not paused and task.status == "paused":
        saved = dict(task.resume_data)
        target = saved.pop("paused_from", None)
        reason = saved.pop("paused_reason", None)
        if target not in {
            "running",
            "queued",
            "waiting_selection",
            "waiting_approval",
            "needs_review",
        }:
            raise ValueError("缺少暂停前的有效恢复位置")
        if target == "running":
            target = "queued"
            task.ready_at = func.clock_timestamp()
        if target == "queued" and (
            _needs_reconciliation(session, task.id) or saved.get("gate_thread")
        ):
            target, reason = "needs_review", "需核对在途操作或确认检查点"
            if not saved.get("gate_thread"):
                saved["receipt_wait"] = task.step_no
        task.resume_data = saved
        task.status = target
        task.reason = reason
    else:
        error = "当前任务状态不支持此指令"

    status = "rejected" if error else "applied"
    receipt = {
        "command_id": str(command_id),
        "status": status,
        "task_status": task.status,
        "req_no": task.req_no,
        "reason": error,
    }
    session.add(
        Command(
            task_id=task.id,
            command_id=command_id,
            kind=kind,
            payload=payload,
            status=status,
            receipt=receipt,
        )
    )
    _event(
        session,
        task,
        f"command.{status}",
        command_id=str(command_id),
        command=kind,
        status=task.status,
    )
    session.flush()
    return receipt
