"""Use a snapshot cursor and small ordered reads. Each SSE iteration releases its session."""

import asyncio
import json
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.ai.gateway import Record
from app.api.dependencies import sessions_for
from app.db.batches import receipt_batches
from app.db.models import (
    Asset,
    Batch,
    Build,
    Decision,
    Game,
    Idea,
    Operation,
    Plan,
    Release,
    Requirement,
    Run,
    Task,
)
from app.db.publication import default_build_id, published_builds
from app.db.tasks import FINAL, start_idea_batch
from app.errors import AppError
from app.production.spec import DEVICES
from app.runtime import active_settings, budget_values
from app.workflow.commands import Instruction, send_command, watch
from app.workflow.transitions import next_on_success

router = APIRouter(tags=["workbench"])


@router.get("/start-options")
def start_options(request: Request):
    with sessions_for(request).begin() as db:
        return [
            {"id": item.id, "title": item.title}
            for item in db.execute(
                select(Idea.id, Idea.title).order_by(Idea.created_at.desc(), Idea.title)
            )
        ]


class StartBatch(Record):
    batch_id: UUID
    idea_ids: list[UUID] = Field(min_length=1, max_length=200)
    mode: Literal["interactive", "automatic", "staged"] = "interactive"
    gates: list[Literal["plan", "test", "judge"]] = Field(default_factory=list, max_length=3)
    selection_limit: int | None = Field(default=None, gt=0, le=200)
    budget: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=6)
    currency: str = Field(default="TOK", pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def validate_mode(self):
        if (self.mode == "staged") != bool(self.gates) or len(set(self.gates)) != len(self.gates):
            raise ValueError("请选择确认节点")
        if len(set(self.idea_ids)) != len(self.idea_ids):
            raise ValueError("同批次创意重复")
        return self


@router.post("/batches")
def start(request: Request, body: StartBatch):
    try:
        with sessions_for(request).begin() as db:
            ids = start_idea_batch(
                db, **budget_values(body, active_settings(request.app.state.settings))
            )
            return {"batch_id": body.batch_id, "task_ids": ids}
    except ValueError as error:
        raise AppError(409, "batch_conflict", str(error)) from None


def _summary(task: Task, game: Game, batch: Batch):
    return {
        "id": task.id,
        "title": game.title,
        "game_id": task.game_id,
        "batch_id": task.batch_id,
        "idea_id": game.idea_id,
        "mode": batch.mode,
        "status": task.status,
        "reason": task.reason,
        "admitted": task.admitted_at is not None,
        "error_code": task.resume_data.get("error_code"),
        "stage": task.stage,
        "phase": task.phase,
        "step_no": task.step_no,
        "req_no": task.req_no,
        "seq": task.event_seq,
        "created_at": task.created_at,
        "playable_build_id": game.playable_build_id,
        "accepted_build_id": game.accepted_build_id,
        "gate_id": task.resume_data.get("gate_id"),
    }


def _base_query():
    return (
        select(Task, Game, Batch)
        .join(Game, Game.id == Task.game_id)
        .join(Batch, Batch.id == Task.batch_id)
        .select_from(Task)
    )


def _progress(db, task: Task, batch: Batch):
    # Only select display fields. Full results and checkpoint identifiers stay private.
    rows = (
        db.execute(
            select(
                Run.id,
                Run.req_no,
                Run.step_no,
                Run.stage,
                Run.phase,
                Run.status,
                Run.finished_at,
                Run.result["outcome"].astext.label("outcome"),
                Run.result["approval"].astext.is_not(None).label("approval"),
            )
            .where(Run.task_id == task.id, Run.finished_at.is_not(None))
            .order_by(Run.finished_at.desc(), Run.id.desc())
            .limit(31)
        )
        .mappings()
        .all()
    )
    return {
        "next": next_on_success(task, batch),
        "recent": [dict(row) for row in rows[:30]],
        "more": len(rows) > 30,
    }


@router.get("/overview")
def overview(request: Request):
    config = active_settings(request.app.state.settings)
    with sessions_for(request).begin() as db:
        return {
            "ideas": db.scalar(select(func.count()).select_from(Idea)),
            "assets": db.scalar(select(func.count()).select_from(Asset)),
            "releases": db.scalar(select(func.count()).select_from(Release)),
            "receipts_due": db.scalar(
                select(func.count()).select_from(receipt_batches().subquery())
            ),
            "counts": dict(
                db.execute(select(Task.status, func.count()).group_by(Task.status)).all()
            ),
            "model": config.llm_model,
            "vision": config.llm_vision_model,
            "configured": config.model_configured,
            "image_configured": config.image_configured,
            "currency": config.price_currency,
            "timeout": config.llm_timeout,
            "default_unit": config.default_unit,
            "default_budget": str(config.default_budget)
            if config.default_budget is not None
            else None,
            "worker_count": config.worker_count,
        }


@router.get("/tasks")
def tasks(
    request: Request,
    status: str | None = None,
    batch_id: UUID | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    stmt = _base_query()
    if batch_id:
        stmt = stmt.where(Task.batch_id == batch_id)
    if status == "active":
        stmt = stmt.where(Task.status.not_in(FINAL))
    elif status:
        stmt = stmt.where(Task.status == status)
    with sessions_for(request).begin() as db:
        rows = db.execute(
            stmt.order_by(Task.created_at.desc(), Task.id).offset(offset).limit(limit + 1)
        ).all()
        return {"items": [_summary(*row) for row in rows[:limit]], "more": len(rows) > limit}


@router.get("/tasks/{key}")
def detail(request: Request, key: UUID):
    with sessions_for(request).begin() as db:
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        row = db.execute(_base_query().where(Task.id == key)).one_or_none()
        if not row:
            raise AppError(404, "task_missing", "任务不存在")
        task, game, batch = row
        req = db.get(Requirement, (key, task.req_no))
        plan = db.get(Plan, task.plan_id) if task.plan_id else None
        edit = task.resume_data.get("edited_plan") if not plan and task.stage == "plan" else None
        decisions = db.execute(
            select(Decision, Run.req_no)
            .join(Run)
            .where(Run.task_id == key)
            .order_by(Run.started_at.desc())
        )
        builds = db.scalars(
            published_builds().where(Build.game_id == game.id).order_by(Build.version_no.desc())
        ).all()
        spent, held = db.execute(
            select(
                func.coalesce(func.sum(Operation.actual_cost), 0),
                func.coalesce(func.sum(Operation.reserved_cost), 0),
            ).where(Operation.task_id == key)
        ).one()
        return {
            **_summary(*row),
            "progress": _progress(db, task, batch),
            "instruction": req.user_text,
            "base_build_id": req.base_build_id,
            "default_build_id": default_build_id(req, builds),
            "locked": req.constraints_json,
            "spent": str(spent),
            "reserved": str(held),
            "currency": batch.currency or "TOK",
            "budget": str(batch.budget) if batch.budget is not None else None,
            "plan": plan.body if plan else None,
            "plan_id": task.plan_id,
            "pending_plan": {
                **edit,
                "schema_version": 1,
                "devices": [device.model_dump() for device in DEVICES],
                "constraints": req.constraints_json,
            }
            if edit
            else None,
            "candidate_build_id": task.candidate_build_id,
            "decisions": [
                {
                    "run_id": d.run_id,
                    "req_no": req_no,
                    "outcome": d.outcome,
                    "rationale": d.rationale,
                    "evidence": d.evidence,
                }
                for d, req_no in decisions
            ],
            "builds": [
                {
                    "id": b.id,
                    "task_id": b.task_id,
                    "version": b.version_no,
                    "kind": b.kind,
                    "run_id": b.run_id,
                    "req_no": b.req_no,
                    "digest": b.digest,
                    "commit": b.git_commit,
                    "created_at": b.created_at,
                }
                for b in builds
            ],
            "events": watch(db, key, max(task.event_seq - 100, 0)),
        }


@router.post("/tasks/{key}/commands")
def act(request: Request, key: UUID, body: Instruction):
    with sessions_for(request).begin() as db:
        return send_command(db, key, body, base=request.app.state.settings)


@router.get("/tasks/{key}/events")
def history(
    request: Request,
    key: UUID,
    after: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=500),
    run_id: UUID | None = None,
):
    with sessions_for(request).begin() as db:
        if db.get(Task, key) is None:
            raise AppError(404, "task_missing", "任务不存在")
        return watch(db, key, after, limit, run_id=run_id)


@router.get("/tasks/{key}/stream")
async def stream(
    request: Request,
    key: UUID,
    after: int = Query(0, ge=0),
    last_event_id: int | None = Header(None, ge=0),
):
    sessions = sessions_for(request)

    def read(cursor):
        with sessions.begin() as db:
            row = db.execute(
                select(Task.event_seq, Task.status).where(Task.id == key)
            ).one_or_none()
            if not row:
                raise AppError(404, "task_missing", "任务不存在")
            return watch(db, key, cursor) if row[0] > cursor else [], row

    cursor = last_event_id if last_event_id is not None else after
    initial = await asyncio.to_thread(read, cursor)
    if cursor > initial[1][0]:
        raise AppError(409, "event_gap", "事件序号超出当前任务范围")

    async def generate():
        nonlocal cursor
        records, snapshot = initial
        quiet = 0
        yield "retry: 1800\n\n"
        while not await request.is_disconnected():
            for event in records:
                cursor = event["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if cursor >= snapshot[0] and snapshot[1] in FINAL:
                yield "event: closed\ndata: {}\n\n"
                return
            if len(records) < 200:
                quiet = 0 if records else quiet + 1
                if quiet >= 20:
                    quiet = 0
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.6)
            try:
                records, snapshot = await asyncio.to_thread(read, cursor)
            except SQLAlchemyError:
                return

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
