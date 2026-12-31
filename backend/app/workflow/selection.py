"""Choose among recommended tasks under a batch lock. Paused and review tasks do not block."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Batch, Decision, Run, Task
from app.db.tasks import _event


def allocate(db: Session) -> int:
    waiting = (
        select(Task.id)
        .where(Task.batch_id == Batch.id, Task.status == "waiting_selection")
        .exists()
    )
    evaluating = (
        select(Task.id)
        .where(
            Task.batch_id == Batch.id,
            Task.stage == "evaluate",
            Task.status.in_(["queued", "running"]),
        )
        .exists()
    )
    batch = db.scalar(
        select(Batch)
        .where(Batch.selection_limit.is_not(None), waiting, ~evaluating)
        .order_by(Batch.created_at, Batch.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not batch:
        return 0
    tasks = list(
        db.scalars(
            select(Task)
            .where(Task.batch_id == batch.id)
            .order_by(Task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if any(t.stage == "evaluate" and t.status in ("queued", "running") for t in tasks):
        return 0
    remaining = max(0, batch.selection_limit - sum(t.admitted_at is not None for t in tasks))
    candidates = []
    for task in tasks:
        if task.status != "waiting_selection":
            continue
        decision = db.scalar(
            select(Decision)
            .join(Run)
            .where(
                Run.task_id == task.id,
                Run.req_no == task.req_no,
                Run.step_no == task.step_no,
                Run.status == "completed",
                Decision.kind == "selection",
                Decision.outcome == "recommend",
            )
        )
        quality = decision.evidence.get("quality") if decision else None
        if type(quality) not in (int, float) or not 0 <= quality <= 100:
            task.status = "needs_review"
            task.reason = "缺少可比较的选题依据"
            _event(db, task, "selection.incomplete", reason=task.reason)
            continue
        candidates.append((task, decision, quality))
    # Stable order breaks exact ties without treating unrelated source popularity as evidence.
    candidates.sort(key=lambda row: (-row[2], row[0].id))
    for rank, (task, decision, quality) in enumerate(candidates, 1):
        admitted = rank <= remaining
        if admitted:
            task.admitted_at = func.clock_timestamp()
            task.ready_at = func.clock_timestamp()
            task.step_no += 1
            task.stage = "plan"
            task.status = "queued"
            task.reason = None
        else:
            task.status = "skipped"
            task.reason = "已推荐，但本批次可用名额已满"
        _event(
            db,
            task,
            "selection.allocated",
            run_id=decision.run_id,
            rank=rank,
            quality=quality,
            admitted=admitted,
            reason=task.reason or decision.rationale,
        )
    return len(candidates)
