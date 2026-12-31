"""Immutable local copies of complete provider responses, independent of the SQL transaction."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

from pydantic import Field, model_validator

from app.ai.gateway import Record, Reply
from app.errors import AppError
from app.harness.files import atomic_write, checked, fingerprint

MAX_BYTES = 25_000_000


class Identity(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def provider(self) -> str: ...
    @property
    def input_hash(self) -> str: ...


def charge(tariff: dict, inputs: int, outputs: int) -> Decimal:
    if tariff["unit"] == "TOK":
        return Decimal(inputs + outputs)
    return (
        (inputs * Decimal(tariff["input"]) + outputs * Decimal(tariff["output"])) / 1_000_000
    ).quantize(Decimal("0.000001"), rounding="ROUND_CEILING")


class Receipt(Record):
    operation_id: UUID
    provider_id: str | None = Field(min_length=1, max_length=512)
    status: Literal["succeeded", "failed", "cancelled"] = "succeeded"
    reply: Reply | None = None
    b64_json: str | None = Field(default=None, min_length=1, max_length=24_000_000)
    actual_cost: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=6)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def validate_payload(self):
        if self.status == "succeeded":
            if (
                (self.reply is None) == (self.b64_json is None)
                or self.actual_cost is not None
                or self.currency
            ):
                raise ValueError("成功回执须包含一份原始结果")
            if self.reply and self.reply.provider_id != self.provider_id:
                raise ValueError("模型返回编号不符")
        elif (
            self.actual_cost is None
            or not self.currency
            or not self.provider_id
            or self.reply
            or self.b64_json
        ):
            raise ValueError("未成功的终态回执需要明确的费用和编号")
        return self

    def model_result(self, unit: str) -> dict:
        data = self.reply.model_dump()
        return {"reply": data, "digest": fingerprint(data), "unit": unit}


def _identity(task_id: UUID, op: Identity):
    return {
        "version": 1,
        "operation_id": str(op.id),
        "task_id": str(task_id),
        "input_hash": op.input_hash,
        "provider": op.provider,
    }


def _path(root, op):
    return checked(root, f"receipts/{op.id}.json")


def save_receipt(root: Path, task_id: UUID, op: Identity, receipt: Receipt):
    if receipt.operation_id != op.id:
        raise AppError(409, "receipt_conflict", "回执与请求编号不一致")
    identity = _identity(task_id, op)
    data = {**identity, "response": receipt.model_dump(mode="json")}
    blob = json.dumps(
        {"digest": fingerprint(data), "data": data},
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    if len(blob) > MAX_BYTES:
        raise AppError(413, "receipt_too_large", "回执过大，需核对原请求")
    try:
        atomic_write(_path(root, op), blob)
    except FileExistsError:
        if read_receipt(root, task_id, op) != receipt:
            raise AppError(409, "receipt_conflict", "同一请求出现不同回执，请核对原记录") from None
    except OSError as exc:
        raise AppError(503, "receipt_storage", "回执写入失败，请核对原请求") from exc


def read_receipt(root: Path, task_id: UUID, op: Identity) -> Receipt | None:
    try:
        path = _path(root, op)
        if path.stat().st_size > MAX_BYTES:
            raise ValueError
        document = json.loads(path.read_bytes())
        data = document["data"]
        if fingerprint(data) != document["digest"]:
            raise ValueError
        receipt = Receipt.model_validate(data.pop("response"))
        if receipt.operation_id != op.id or data != _identity(task_id, op):
            raise ValueError
        return receipt
    except FileNotFoundError:
        return None
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise AppError(
            409, "receipt_corrupt", "本机回执损坏或与原操作不符，已保留预留额度"
        ) from exc
