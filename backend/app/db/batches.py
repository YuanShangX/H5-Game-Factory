"""Batch accounting reads and concurrent, auditable budget adjustments."""

from collections import Counter, defaultdict
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Batch, Event, Game, Operation, Run, Task
from app.db.operations import TERMINAL, batch_usage, requires_receipt
from app.db.tasks import FINAL, _event, _needs_reconciliation
from app.errors import AppError
from app.harness.files import fingerprint


def amount(value: Decimal | None):
    return format(value.normalize(), "f") if value is not None else None


def receipt_batches():
    """One row per unresolved operation, including those from completed tasks."""
    return (
        select(Task.batch_id)
        .join(Operation, Task.id == Operation.task_id)
        .join(Run, Run.id == Operation.first_run_id)
        .where(requires_receipt())
    )


def summaries(db: Session, batches: list[Batch]) -> list[dict]:
    if not batches:
        return []
    ids = [b.id for b in batches]
    counts = defaultdict(Counter)
    admitted = Counter()
    titles = defaultdict(list)
    for row in db.execute(
        select(Task.batch_id, Task.status, Task.admitted_at, Game.title)
        .join(Game, Game.id == Task.game_id)
        .where(Task.batch_id.in_(ids))
        .order_by(Task.id)
    ):
        counts[row.batch_id][row.status] += 1
        admitted[row.batch_id] += int(row.admitted_at is not None)
        if len(titles[row.batch_id]) < 3:
            titles[row.batch_id].append(row.title)
    totals = {
        key: (spent, held, pending, to_check)
        for key, spent, held, pending, to_check in db.execute(
            select(
                Task.batch_id,
                func.coalesce(func.sum(Operation.actual_cost), 0),
                func.sum(Operation.reserved_cost),
                func.count().filter(Operation.status.not_in(TERMINAL)),
                func.count().filter(requires_receipt()),
            )
            .join(Operation, Task.id == Operation.task_id)
            .join(Run, Run.id == Operation.first_run_id)
            .where(Task.batch_id.in_(ids))
            .group_by(Task.batch_id)
        )
    }
    results = []
    for batch in batches:
        statuses = counts[batch.id]
        spent, held, pending, to_check = totals.get(batch.id, (Decimal(0), Decimal(0), 0, 0))
        remaining = batch.budget - spent - held if batch.budget is not None else None
        results.append(
            {
                "id": batch.id,
                "created_at": batch.created_at,
                "mode": batch.mode,
                "gates": batch.gates,
                "selection_limit": batch.selection_limit,
                "titles": titles[batch.id],
                "counts": dict(statuses),
                "admitted": admitted[batch.id],
                "total": statuses.total(),
                "finished": sum(statuses[s] for s in FINAL),
                "currency": batch.currency or "TOK",
                "budget": amount(batch.budget),
                "spent": amount(spent),
                "held": amount(held),
                "remaining": amount(remaining),
                "pending": pending,
                "receipts_due": to_check,
            }
        )
    return results


def detail(db: Session, key: UUID):
    batch = db.get(Batch, key)
    if not batch:
        raise AppError(404, "batch_missing", "批次不存在")
    summary = summaries(db, [batch])[0]
    rows = db.execute(
        select(
            Operation.id,
            Operation.task_id,
            Game.title,
            Operation.op_key,
            Operation.provider,
            Operation.input_hash,
            Operation.external_id,
            Operation.status,
            Operation.reserved_cost,
            Operation.req_no,
            Operation.step_no,
            Operation.updated_at,
            Run.worker_id,
            Run.status.label("run_status"),
            Operation.result.has_key("reply").label("has_reply"),
        )
        .join(Task, Task.id == Operation.task_id)
        .join(Game, Game.id == Task.game_id)
        .join(Run, Run.id == Operation.first_run_id)
        .where(Task.batch_id == key, Operation.status.not_in(TERMINAL))
        .order_by(Operation.updated_at, Operation.id)
    )
    summary["operations"] = [
        {
            **dict(r._mapping),
            "reserved_cost": amount(r.reserved_cost),
            "has_reply": bool(r.has_reply),
        }
        for r in rows
    ]
    summary["adjustments"] = [
        {**r.payload["adjustment"], "created_at": r.created_at}
        for r in db.scalars(
            select(Event)
            .join(Task, Task.id == Event.task_id)
            .where(Task.batch_id == key, Event.kind == "budget.changed")
            .order_by(Event.seq.desc())
            .limit(20)
        )
    ]
    summary["workers"] = [
        dict(r._mapping)
        for r in db.execute(
            select(Run.worker_id, Run.task_id, Run.started_at, Game.title, Task.stage)
            .join(Task, Task.active_run_id == Run.id)
            .join(Game, Game.id == Task.game_id)
            .where(Task.batch_id == key, Task.lease_until > func.clock_timestamp())
            .order_by(Run.started_at)
        )
    ]
    return summary


def adjust(
    db: Session,
    key: UUID,
    *,
    command_id: UUID,
    expected: Decimal | None,
    budget: Decimal | None,
    currency: str,
    reason: str,
    resume_waiting: bool,
) -> dict:
    batch = db.get(Batch, key, with_for_update=True, populate_existing=True)
    if not batch:
        raise AppError(404, "batch_missing", "批次不存在")
    # The first task is a stable event stream for this immutable batch membership.
    tasks = list(
        db.scalars(
            select(Task)
            .where(Task.batch_id == key)
            .order_by(Task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if not tasks:
        raise AppError(409, "empty_batch", "批次没有关联任务")
    request = {
        "command_id": str(command_id),
        "expected": amount(expected),
        "budget": amount(budget),
        "currency": currency,
        "reason": reason,
        "resume_waiting": resume_waiting,
    }
    prior = db.scalar(
        select(Event).where(
            Event.task_id == tasks[0].id,
            Event.kind == "budget.changed",
            Event.payload["command_id"].astext == str(command_id),
        )
    )
    if prior:
        if prior.payload["input_hash"] != fingerprint(request):
            raise AppError(409, "adjustment_conflict", "该编号已用于另一笔预算调整")
        return prior.payload["adjustment"]
    if expected != batch.budget or currency != (batch.currency or "TOK"):
        raise AppError(409, "budget_changed", "预算或单位已变动，请刷新后重新核对")
    if expected == budget:
        raise AppError(422, "budget_unchanged", "请填写新的上限")
    spent, held = batch_usage(db, key)
    if budget is not None and budget < spent + held:
        raise AppError(
            409, "budget_committed", f"不能低于已结算和预留合计 {amount(spent + held)} {currency}"
        )
    batch.budget = budget
    batch.currency = currency
    resumed = []
    if resume_waiting and expected is not None and (budget is None or budget > expected):
        for task in tasks:
            if (
                task.status == "needs_review"
                and task.resume_data.get("error_code") == "budget"
                and not task.resume_data.get("gate_thread")
                and not _needs_reconciliation(db, task.id)
            ):
                task.status = "queued"
                task.reason = None
                task.ready_at = func.clock_timestamp()
                task.resume_data = {
                    k: v
                    for k, v in task.resume_data.items()
                    if k not in {"retry_count", "error_code", "new_attempt", "receipt_wait"}
                }
                resumed.append(str(task.id))
                _event(db, task, "budget.resumed", command_id=str(command_id), status="queued")
    result = {**request, "resumed": resumed}
    _event(
        db,
        tasks[0],
        "budget.changed",
        command_id=str(command_id),
        input_hash=fingerprint(request),
        adjustment=result,
    )
    db.flush()
    return result
