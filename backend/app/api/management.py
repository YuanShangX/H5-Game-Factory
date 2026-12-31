"""Local operator endpoints. Never send raw model messages or credentials to the UI."""

from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import Field
from sqlalchemy import select

from app.ai.gateway import Record
from app.api.dependencies import sessions_for
from app.db.batches import adjust, detail, receipt_batches, summaries
from app.db.models import Batch
from app.providers import Amount, Options, Unit
from app.runtime import read_runtime, save_options
from app.workflow.pool import capacity
from app.workflow.reconciliation import Accounting, account, reconcile

router = APIRouter(tags=["management"])


class ChangeOptions(Record):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    options: Options


class BudgetUpdate(Record):
    command_id: UUID
    expected: Amount | None
    budget: Amount | None
    currency: Unit
    reason: str = Field(min_length=1, max_length=400)
    resume_waiting: bool = False


@router.get("/system/settings")
def settings(request: Request):
    base = request.app.state.settings
    runtime = read_runtime(base)
    current = runtime.book.settings(base)
    choices = Options.from_settings(current)
    return {
        "options": choices,
        "revision": runtime.revision,
        "configured": current.model_configured,
        "image_configured": current.image_configured,
        "model_connection": bool(current.llm_base_url and current.llm_api_key.get_secret_value()),
        "image_connection": bool(
            current.image_base_url and current.image_api_key.get_secret_value()
        ),
        "model_lookup": bool(current.llm_receipt_path),
        "image_lookup": bool(current.image_receipt_path),
        "capacity": capacity(base),
    }


@router.post("/system/settings")
def change_settings(request: Request, body: ChangeOptions):
    save_options(sessions_for(request), request.app.state.settings, body.revision, body.options)
    return settings(request)


@router.get("/batches")
def batches(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    needs_receipt: bool = False,
):
    query = select(Batch)
    if needs_receipt:
        query = query.where(Batch.id.in_(receipt_batches()))
    with sessions_for(request).begin() as db:
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        rows = list(
            db.scalars(
                query.order_by(Batch.created_at.desc(), Batch.id).offset(offset).limit(limit + 1)
            )
        )
        return {
            "items": summaries(db, rows[:limit]),
            "more": len(rows) > limit,
            "capacity": capacity(request.app.state.settings),
        }


@router.get("/batches/{key}")
def batch(request: Request, key: UUID):
    with sessions_for(request).begin() as db:
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return {**detail(db, key), "capacity": capacity(request.app.state.settings)}


@router.post("/batches/{key}/budget")
def budget(request: Request, key: UUID, body: BudgetUpdate):
    with sessions_for(request).begin() as db:
        return adjust(db, key, **body.model_dump())


@router.post("/operations/{key}/check")
async def check(request: Request, key: UUID):
    return await reconcile(sessions_for(request), request.app.state.settings, key)


@router.post("/operations/{key}/account")
def confirm(request: Request, key: UUID, body: Accounting):
    return account(sessions_for(request), request.app.state.settings, key, body)
