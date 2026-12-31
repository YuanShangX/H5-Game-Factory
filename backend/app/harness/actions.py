"""Idempotency, reservations and receipts for calls that outlive a worker lease."""

import asyncio
import json
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from typing import TypeVar
from uuid import UUID

from langchain_core.messages import BaseMessage
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from app.ai.gateway import Reply, prompt
from app.db.models import Operation
from app.db.operations import record_operation, reserve_operation
from app.errors import AppError
from app.harness.context import Context, Obsolete, authorized
from app.harness.files import fingerprint
from app.harness.receipts import Receipt, charge, save_receipt

T = TypeVar("T", bound=BaseModel)
ZERO = Decimal(0)
logger = logging.getLogger("app.receipts")
_receiving: set[asyncio.Task] = set()


@dataclass(frozen=True)
class Ticket:
    id: UUID
    prior: dict | None
    provider: str
    input_hash: str


async def receive_once(ticket: Ticket, coroutine):
    """Keep only a single outbound request and its receipt alive after lease loss.

    The caller owns all subsequent tools and transitions. It remains cancellable.
    Authorization and the reserved -> submitted transition happen inside this task.
    """
    task = asyncio.create_task(coroutine, name="receipt-" + str(ticket.id))
    _receiving.add(task)
    task.add_done_callback(_receiving.discard)

    def detached(done):
        if not done.cancelled() and (error := done.exception()):
            logger.warning("late receipt %s needs review (%s)", ticket.id, type(error).__name__)

    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(detached)
        raise


async def drain_receipts():
    active = [t for t in _receiving if t.get_loop() is asyncio.get_running_loop()]
    if active:
        await asyncio.gather(*active, return_exceptions=True)


def reserve(ctx: Context, key: str, provider: str, digest: str, amount: Decimal = ZERO) -> Ticket:
    key = ctx.resume.get("replacement_keys", {}).get(key, key)
    with ctx.sessions.begin() as db:
        try:
            reservation = reserve_operation(
                db, ctx.claim, op_key=key, provider=provider, input_hash=digest, amount=amount
            )
        except ValueError as ex:
            if type(ex) is not ValueError:
                raise
            authorized(db, ctx.claim, lock=False)
            raise AppError(
                409, "operation_mismatch", "本步骤已登记不同输入，需要核对原操作"
            ) from None
        if reservation.created:
            return Ticket(reservation.operation_id, None, provider, digest)
        record = db.get(Operation, reservation.operation_id)
        if record.status != "succeeded" or record.result is None:
            raise AppError(409, "reconcile", "已有调用尚未确认可复用，禁止重复提交")
        return Ticket(record.id, record.result, provider, digest)


def settle(
    ctx: Context,
    ticket: Ticket,
    status: str,
    *,
    cost: Decimal | None = None,
    result: dict | None = None,
    external_id: str | None = None,
):
    with ctx.sessions.begin() as db:
        try:
            record_operation(
                db,
                ticket.id,
                status=status,
                actual_cost=cost,
                result=result,
                external_id=external_id,
                claim=ctx.claim if status == "submitted" else None,
            )
        except ValueError as exc:
            if status == "submitted":
                raise Obsolete() from exc
            raise AppError(
                409, "receipt_conflict", "回执与已登记的操作不一致，请核对原操作"
            ) from exc


def _tariff(ctx: Context) -> dict:
    unit = ctx.batch.currency or "TOK"
    if unit == "TOK":
        return {"unit": unit}
    s = ctx.settings
    if unit != s.price_currency or s.input_per_million is None or s.output_per_million is None:
        raise AppError(409, "pricing_missing", "未配置此币种的模型单价，不能按金额预留")
    return {"unit": unit, "input": str(s.input_per_million), "output": str(s.output_per_million)}


def _provider(ctx: Context, model: str) -> str:
    return f"chat:{fingerprint(ctx.settings.llm_base_url)[:16]}:{model}"


async def model_call(
    ctx: Context,
    key: str,
    messages: list[BaseMessage],
    *,
    schema: type[BaseModel] | None = None,
    tools: tuple[type[BaseModel], ...] = (),
    tool_choice: str | None = None,
    max_tokens: int = 4096,
) -> Reply:
    """Use token units by default. Currency batches require explicitly configured prices."""
    vision = any(isinstance(m.content, list) for m in messages)
    model = ctx.gateway.model_for(vision)
    payload = {
        # LangChain generates a random message id on each reconstruction. Tool call IDs,
        # names and argument values are part of the actual request and remain in the hash.
        "messages": [
            m.model_dump(mode="json", exclude={"id", "response_metadata"}) for m in messages
        ],
        "schema": schema.model_json_schema() if schema else None,
        "tools": [t.model_json_schema() for t in tools],
        "choice": tool_choice,
        "limit": max_tokens,
    }
    # One token per UTF-8 byte plus framing overhead is a conservative allowance for text.
    # Images are base64 encoded in this estimate. A provider rate change requires reconciliation.
    input_limit = len(json.dumps(payload, ensure_ascii=False).encode()) + 256 + 32 * len(messages)
    tariff = _tariff(ctx)
    amount = charge(tariff, input_limit, max_tokens)
    ticket = await asyncio.to_thread(
        reserve, ctx, "model:" + key, _provider(ctx, model), fingerprint(payload), amount
    )
    if ticket.prior is not None:
        reply = Reply.model_validate(ticket.prior["reply"])
        if fingerprint(reply.model_dump()) != ticket.prior.get("digest"):
            raise AppError(409, "receipt_mismatch", "已保存模型回执摘要不符")
        return reply
    count = 0
    last = 0.0

    async def observe(text: str):
        nonlocal count, last
        count += len(text)
        if time.monotonic() - last >= 1.5:
            last = time.monotonic()
            # Missing progress events must not interrupt an already accepted response.
            with suppress(Obsolete, SQLAlchemyError):
                await asyncio.to_thread(ctx.emit, "model.streaming", characters=count, action=key)

    async def receive():
        submitted = False
        try:
            await asyncio.to_thread(ctx.check)
            contract = {**tariff, "tools": [t.__name__ for t in tools], "choice": tool_choice}
            await asyncio.to_thread(settle, ctx, ticket, "submitted", result={"request": contract})
            submitted = True
            reply = await ctx.gateway.complete(
                messages,
                schema=schema,
                tools=tools,
                tool_choice=tool_choice,
                on_delta=observe,
                operation_id=ticket.id,
                max_tokens=max_tokens,
            )
        except (AppError, asyncio.CancelledError) as error:
            code = getattr(error, "code", "cancelled")
            rejected = not submitted or code in {
                "model_auth",
                "model_request",
                "model_rate_limit",
                "model_not_sent",
            }
            await asyncio.shield(
                asyncio.to_thread(
                    settle,
                    ctx,
                    ticket,
                    "failed" if rejected else "unknown",
                    cost=ZERO if rejected else None,
                    result={"code": code},
                )
            )
            raise
        receipt = Receipt(operation_id=ticket.id, provider_id=reply.provider_id, reply=reply)
        await asyncio.shield(
            asyncio.to_thread(
                save_receipt, ctx.settings.data_root, ctx.claim.task_id, ticket, receipt
            )
        )
        result = receipt.model_result(tariff["unit"])
        if reply.input_tokens is None or reply.output_tokens is None:
            await asyncio.to_thread(
                settle, ctx, ticket, "unknown", result=result, external_id=reply.provider_id
            )
            raise AppError(409, "usage_unknown", "模型未返回用量，请先核对费用")
        cost = charge(tariff, reply.input_tokens, reply.output_tokens)
        await asyncio.to_thread(
            settle,
            ctx,
            ticket,
            "succeeded",
            cost=cost,
            result=result,
            external_id=reply.provider_id,
        )
        return reply, cost

    reply, cost = await receive_once(ticket, receive())
    await asyncio.to_thread(
        ctx.emit,
        "model.completed",
        action=key,
        input_tokens=reply.input_tokens,
        output_tokens=reply.output_tokens,
    )
    if cost > amount:
        raise AppError(409, "over_reservation", "实际用量超出预留，请检查计费配置")
    return reply


async def structured(
    ctx: Context,
    key: str,
    schema: type[T],
    instructions: str,
    user: str,
    *,
    images=(),
    max_tokens: int = 4096,
) -> T:
    response = await model_call(
        ctx, key, prompt(instructions, user, images), schema=schema, max_tokens=max_tokens
    )
    return response.parse(schema)
