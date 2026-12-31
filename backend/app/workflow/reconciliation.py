"""Resolve an original operation without holding a SQL transaction during I/O."""

import asyncio
import base64
import logging
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.ai.gateway import Record, Reply
from app.ai.receipts import lookup
from app.config import Settings
from app.db.models import Batch, Operation, Run, Task
from app.db.operations import (
    TERMINAL,
    batch_usage,
    failed_actions,
    lock_operation,
    record_operation,
    replace_failed,
    requires_receipt,
)
from app.db.tasks import _event, _needs_reconciliation
from app.errors import AppError
from app.harness.files import fingerprint
from app.harness.receipts import Receipt, charge, read_receipt, save_receipt
from app.production.assets import register_asset
from app.production.media import decode_image
from app.production.spec import AssetSpec
from app.task_settings import for_task, retire

logger = logging.getLogger("app.receipts")
LOCAL_PROVIDERS = {"local.git", "local.media.v1", "local.compiler", "local.zip"}


def _conflict():
    return AppError(409, "receipt_conflict", "回执、调用编号、计费信息或产物不一致，请核对原操作")


def _snapshot(sessions, key: UUID):
    with sessions() as db:
        op = db.get(Operation, key)
        if not op:
            raise AppError(404, "operation_missing", "调用不存在")
        if op.status not in TERMINAL and db.get(Run, op.first_run_id).status == "running":
            raise AppError(409, "operation_active", "原执行尚未结束，请稍后再核对")
        unit = db.scalar(select(Batch.currency).join(Task).where(Task.id == op.task_id)) or "TOK"
        return op, unit


def _check_reply(op, reply: Reply, contract: dict):
    choice = contract.get("choice")
    if (
        not (reply.text or reply.calls)
        or len({c.id for c in reply.calls}) != len(reply.calls)
        or any(c.name not in contract.get("tools", []) for c in reply.calls)
        or choice
        and (not reply.calls or any(c.name != choice for c in reply.calls))
        or not op.provider.startswith("chat:")
        or op.provider.split(":", 2)[-1] != reply.model
    ):
        raise _conflict()


def apply_receipt(
    sessions, settings: Settings, op: Operation, unit: str, receipt: Receipt, *, capture: bool
) -> str:
    if op.id != receipt.operation_id or op.external_id and op.external_id != receipt.provider_id:
        raise _conflict()
    contract = (op.result or {}).get("request", {})
    if contract.get("unit", unit) != unit:
        raise _conflict()
    status = receipt.status
    if status != "succeeded":
        if receipt.currency != unit:
            raise _conflict()
        cost = receipt.actual_cost
        result = {"code": "provider_" + status, "unit": unit}
    elif reply := receipt.reply:
        _check_reply(op, reply, contract)
        result = receipt.model_result(unit)
        if reply.input_tokens is None or reply.output_tokens is None:
            status, cost = "unknown", None
        else:
            cost = charge({**contract, "unit": unit}, reply.input_tokens, reply.output_tokens)
    else:
        spec = AssetSpec.model_validate(contract["spec"])
        if (
            spec.method != "image"
            or not op.provider.startswith("images:")
            or not contract["terms"].strip()
            or Decimal(contract["cost"]) != op.reserved_cost
        ):
            raise _conflict()
        raw = base64.b64decode(receipt.b64_json, validate=True)
        content = decode_image(raw, (spec.width, spec.height))
        if capture:
            save_receipt(settings.data_root, op.task_id, op, receipt)
        register_asset(
            sessions,
            settings.data_root,
            op.id,
            spec,
            content,
            external_id=receipt.provider_id,
            cost=op.reserved_cost,
            image_model=op.provider.split(":", 2)[-1],
            image_terms=contract["terms"],
        )
        return status
    # Never persist an incompatible supplier answer as the immutable original.
    # Validate the operation, pricing and result type before publishing it.
    if capture:
        save_receipt(settings.data_root, op.task_id, op, receipt)
    with sessions.begin() as db:
        record_operation(
            db,
            op.id,
            status=status,
            actual_cost=cost,
            result=result,
            external_id=receipt.provider_id,
        )
    return status


def resume_verified(sessions, key: UUID) -> bool:
    # An old reply can only unblock a suspended replay of exactly the same step.
    # A new requirement, a human approval, or an explicit pause always takes precedence.
    with sessions.begin() as db:
        task = db.get(Task, key, with_for_update=True)
        if (
            not task
            or task.status != "needs_review"
            or task.resume_data.get("receipt_wait") != task.step_no
            or task.resume_data.get("gate_thread")
            or _needs_reconciliation(db, key)
        ):
            return False
        current = select(Operation.id).where(
            Operation.task_id == key,
            Operation.step_no == task.step_no,
            Operation.req_no == task.req_no,
        )
        if not db.scalar(select(current.exists())):
            return False
        saved = dict(task.resume_data)
        saved.pop("receipt_wait", None)
        cap = db.get(Batch, task.batch_id).budget
        failed = failed_actions(db, task)
        local = {
            k: v for k, v in failed.items() if db.get(Operation, v).provider in LOCAL_PROVIDERS
        }
        if local:
            saved = replace_failed(saved, local)
        if failed.keys() - local.keys():
            task.reason = "费用已核实，原操作没有可复用的结果。请复核后再发起新尝试"
            saved["new_attempt"] = True
        elif cap is not None and sum(batch_usage(db, task.batch_id)) > cap:
            task.reason = "实际费用超过批次预算，请调整预算后复核"
            saved.update(error_code="budget", new_attempt=False)
        else:
            task.status = "queued"
            task.reason = None
            task.ready_at = func.clock_timestamp()
            for name in ("new_attempt", "retry_count", "error_code"):
                saved.pop(name, None)
        task.resume_data = saved
        _event(db, task, "receipt.checked", status=task.status, reason=task.reason)
        return task.status == "queued"


def _abandon_local(sessions, op):
    # A vanished worker's private worktree is never used as the new worktree.
    # Rebuild local bytes there only after confirming the original run is over.
    with sessions.begin() as db:
        _, _, current = lock_operation(db, op.id)
        if current.status == "reserved" and db.get(Run, op.first_run_id).status != "running":
            record_operation(
                db,
                op.id,
                status="cancelled",
                actual_cost=Decimal(0),
                result={"code": "private_output_unconfirmed"},
            )
        return current.status


def _lookup_settings(sessions, base: Settings, task_id: UUID) -> Settings:
    with sessions() as db:
        return for_task(db, base, task_id)


async def reconcile(
    sessions, settings: Settings, key: UUID, *, transport=None, remote: bool = True
):
    op, unit = await asyncio.to_thread(_snapshot, sessions, key)
    status = op.status
    source = "database"
    if status == "reserved" and op.provider in LOCAL_PROVIDERS and not op.reserved_cost:
        status = await asyncio.to_thread(_abandon_local, sessions, op)
        source = "abandoned_worktree"
    if status not in TERMINAL:
        receipt = await asyncio.to_thread(read_receipt, settings.data_root, op.task_id, op)
        source = "local"
        if not receipt and remote:
            original = await asyncio.to_thread(_lookup_settings, sessions, settings, op.task_id)
            receipt = await lookup(original, op.provider, key, transport=transport)
            source = "provider"
        if not receipt:
            return {
                "operation_id": key,
                "status": status,
                "source": "unconfirmed",
                "resumed": False,
            }
        try:
            status = await asyncio.to_thread(
                apply_receipt, sessions, settings, op, unit, receipt, capture=source == "provider"
            )
        except (ValueError, KeyError, TypeError, ArithmeticError, IntegrityError) as exc:
            raise _conflict() from exc
    resumed = await asyncio.to_thread(resume_verified, sessions, op.task_id)
    return {"operation_id": key, "status": status, "source": source, "resumed": resumed}


class Accounting(Record):
    input_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    provider: str = Field(min_length=1, max_length=512)
    provider_id: str = Field(min_length=1, max_length=512)
    unit: str = Field(pattern=r"^[A-Z]{3}$")
    actual_cost: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    outcome: Literal["failed", "cancelled", "billed_without_result", "confirmed_reply"]
    evidence: str = Field(min_length=6, max_length=1000)


def account(sessions, settings: Settings, key: UUID, body: Accounting) -> dict:
    """A human confirms a real bill. No API field accepts manufactured AI output."""
    try:
        prior, _ = _snapshot(sessions, key)
        if prior.status not in TERMINAL:
            # Check the independent file before taking the batch lock. A worker
            # may have stopped after receipt capture but before the SQL commit.
            original = read_receipt(settings.data_root, prior.task_id, prior)
            if original and (
                not original.reply
                or body.outcome != "confirmed_reply"
                or original.model_result(body.unit)["digest"] != (prior.result or {}).get("digest")
                or original.reply.input_tokens is not None
                and original.reply.output_tokens is not None
            ):
                raise AppError(409, "receipt_available", "本机已有回执，请先查询原操作并核对结果")
        with sessions.begin() as db:
            batch, task, op = lock_operation(db, key)
            proof = body.model_dump(mode="json")
            if (
                body.input_hash != op.input_hash
                or body.provider != op.provider
                or (batch.currency or "TOK") != body.unit
                or db.get(Run, op.first_run_id).status == "running"
                or not op.provider.startswith(("chat:", "images:"))
            ):
                raise _conflict()
            if op.status in TERMINAL:
                if (op.result or {}).get("accounting") != proof:
                    raise _conflict()
                return {"operation_id": key, "status": op.status, "replayed": True}
            saved = op.result or {}
            if ("reply" in saved) != (body.outcome == "confirmed_reply"):
                raise _conflict()
            data = {"accounting": proof, "unit": body.unit}
            status = "cancelled" if body.outcome == "cancelled" else "failed"
            if body.outcome == "confirmed_reply":
                # Only a response already recorded by the gateway can be reused.
                reply = Reply.model_validate(saved["reply"])
                _check_reply(op, reply, saved.get("request", {}))
                if (
                    fingerprint(reply.model_dump()) != saved.get("digest")
                    or reply.provider_id
                    and reply.provider_id != body.provider_id
                    or reply.input_tokens is not None
                    and reply.output_tokens is not None
                ):
                    raise _conflict()
                data.update(reply=reply.model_dump(), digest=saved["digest"])
                status = "succeeded"
            record_operation(
                db,
                key,
                status=status,
                actual_cost=body.actual_cost,
                result=data,
                external_id=body.provider_id,
            )
            _event(
                db,
                task,
                "receipt.accounted",
                run_id=op.first_run_id,
                operation_id=str(key),
                outcome=body.outcome,
                actual_cost=str(body.actual_cost),
                unit=body.unit,
                evidence_digest=fingerprint(proof),
            )
            if (task.req_no, task.step_no) == (
                op.req_no,
                op.step_no,
            ) and task.status in {"needs_review", "paused"}:
                state = {
                    **task.resume_data,
                    "new_attempt": status != "succeeded",
                    "receipt_wait": None,
                }
                reason = "已核账，请复核后" + (
                    "复用已保存的回复"
                    if status == "succeeded"
                    else "发起新尝试，缺少结果的调用可能再次计费"
                )
                if task.status == "paused":
                    state.update(paused_from="needs_review", paused_reason=reason)
                else:
                    task.reason = reason
                task.resume_data = state
            return {"operation_id": key, "status": status, "replayed": False}
    except (ValueError, KeyError, TypeError, IntegrityError) as exc:
        raise _conflict() from exc


def _pending(sessions, task_id: UUID | None):
    with sessions.begin() as db:
        if task_id is None:
            retire(db)
        query = (
            select(Operation.id)
            .join(Run, Run.id == Operation.first_run_id)
            .where(requires_receipt())
        )
        waits = select(Task.id).where(
            Task.status == "needs_review",
            Task.resume_data["receipt_wait"].as_integer() == Task.step_no,
        )
        if task_id:
            query = query.where(Operation.task_id == task_id)
            waits = waits.where(Task.id == task_id)
        return list(db.scalars(query.order_by(Operation.updated_at))), list(db.scalars(waits))


async def recover_receipts(
    sessions, settings: Settings, task_id: UUID | None = None, *, remote: bool = True
):
    operations, waiting = await asyncio.to_thread(_pending, sessions, task_id)
    # Keep connection and task counts bounded, even after a long outage. The
    # iterator is consumed only on the event loop, never by database threads.
    pending = iter(operations)

    async def sweep():
        for key in pending:
            try:
                await reconcile(sessions, settings, key, remote=remote)
            except AppError as exc:
                logger.warning("receipt %s remains unverified (%s)", key, exc.code)

    async with asyncio.TaskGroup() as group:
        for _ in range(min(4, len(operations))):
            group.create_task(sweep())
    for key in waiting:
        await asyncio.to_thread(resume_verified, sessions, key)
