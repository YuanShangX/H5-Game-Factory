"""Start a new admitted task from a playable version, preserving the original game history."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import Batch, Build, Game, Requirement, Task
from app.db.publication import published_builds
from app.db.tasks import FINAL, _event
from app.errors import AppError
from app.harness.files import fingerprint


def continue_game(
    db: Session,
    build_id: UUID,
    *,
    batch_id: UUID,
    instruction: str,
    locked: list[str],
    mode: str,
    gates: list[str],
    budget: Decimal | None,
    currency: str,
    default_fields: frozenset[str] = frozenset(),
) -> UUID:
    build = db.scalar(published_builds().where(Build.id == build_id))
    if not build:
        raise AppError(409, "build_unavailable", "所选基线不可用")
    game = db.get(Game, build.game_id, with_for_update=True, populate_existing=True)
    request_hash = fingerprint(
        {
            "base": str(build_id),
            "instruction": instruction,
            "locked": locked,
            "mode": mode,
            "gates": gates,
            "budget": {"default": True}
            if "budget" in default_fields
            else (str(budget.normalize()) if budget is not None else None),
            "currency": {"default": True} if "currency" in default_fields else currency,
        }
    )
    created = db.scalar(
        insert(Batch)
        .values(
            id=batch_id,
            request_hash=request_hash,
            mode=mode,
            gates=gates,
            budget=budget,
            currency=currency,
        )
        .on_conflict_do_nothing(index_elements=[Batch.id])
        .returning(Batch.id)
    )
    if not created:
        if db.get(Batch, batch_id).request_hash != request_hash:
            raise AppError(409, "batch_conflict", "此请求编号已用于其他任务")
        return db.scalars(
            select(Task.id).where(Task.batch_id == batch_id, Task.game_id == game.id)
        ).one()
    if db.scalar(select(Task.id).where(Task.game_id == game.id, Task.status.not_in(FINAL))):
        raise AppError(409, "task_active", "这款游戏还有未结束的任务，请在原工作台继续")
    base = db.get(Requirement, (build.task_id, build.req_no))
    task = Task(
        game_id=game.id,
        batch_id=batch_id,
        stage="plan",
        phase="polish",
        admitted_at=func.clock_timestamp(),
    )
    db.add(task)
    db.flush()
    db.add(
        Requirement(
            task_id=task.id,
            game_id=game.id,
            req_no=1,
            base_build_id=build.id,
            user_text=instruction,
            constraints_json=list(dict.fromkeys([*base.constraints_json, *locked])),
        )
    )
    _event(
        db,
        task,
        "task.created",
        game_id=str(game.id),
        idea_id=str(game.idea_id),
        base_build_id=str(build.id),
        summary=f"从 v{build.version_no} 继续开发，保留历史版本",
    )
    db.flush()
    return task.id
