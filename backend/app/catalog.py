"""Catalog writes share normalization and exact-match semantics with offline imports."""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Annotated
from uuid import UUID

from pydantic import Field, StringConstraints
from sqlalchemy import select

from app.ai.gateway import Gateway, Record, prompt
from app.db.ideas import import_descriptions
from app.db.models import Idea, IdeaSource
from app.errors import AppError
from app.harness.files import atomic_write, checked, fingerprint

Tag = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=24, pattern=r"^[^,，\x00\r\n]+$"
    ),
]


class Tags(Record):
    tags: list[Tag] = Field(default_factory=list, max_length=12)


class Manual(Tags):
    request_id: UUID
    description: Annotated[
        str,
        StringConstraints(
            strip_whitespace=False, min_length=1, max_length=10000, pattern=r"^[^\x00]+$"
        ),
    ]


class Generate(Record):
    request_id: UUID
    topic: str = Field(min_length=1, max_length=1000, pattern=r"^[^\x00]+$")
    count: int = Field(ge=1, le=8, default=3)


class Draft(Record):
    title: str = Field(min_length=1, max_length=80, pattern=r"^[^\r\n\x00]+$")
    description: str = Field(min_length=12, max_length=2400, pattern=r"^[^\x00]+$")
    tags: list[Tag] = Field(min_length=1, max_length=6)


class Collection(Record):
    ideas: list[Draft] = Field(min_length=1, max_length=8)


def save(
    db, kind: str, request_id: UUID, descriptions: list[str], tags: list[list[str]], origin: dict
) -> dict:
    key = kind + ":" + str(request_id)
    result = import_descriptions(
        db, descriptions, kind=kind, request_id=str(request_id), origin=origin
    )
    rows = list(
        db.scalars(
            select(IdeaSource).where(IdeaSource.source_key == key).order_by(IdeaSource.source_no)
        )
    )
    if len(rows) != len(descriptions) or any(
        row.origin.get("request_hash") != origin["request_hash"]
        or row.raw_description != descriptions[int(row.source_no) - 1]
        for row in rows
    ):
        raise AppError(409, "idea_request_conflict", "此请求编号已用于其他创意")
    if result.new_sources:
        for row in sorted(rows, key=lambda r: r.idea_id):
            idea = db.get(Idea, row.idea_id, with_for_update=True)
            idea.tags = list(dict.fromkeys([*idea.tags, *tags[int(row.source_no) - 1]]))[:12]
    return {**asdict(result), "ids": [str(row.idea_id) for row in rows]}


def create_manual(db, body: Manual) -> dict:
    return save(
        db,
        "manual",
        body.request_id,
        [body.description],
        [body.tags],
        {"request_hash": fingerprint(body.model_dump(mode="json"))},
    )


def _save_generation(sessions, body, receipt):
    items = Collection.model_validate(receipt["collection"]).ideas
    with sessions.begin() as db:
        return save(
            db,
            "ai",
            body.request_id,
            [d.title + "\n" + d.description for d in items],
            [d.tags for d in items],
            receipt["origin"],
        )


def _open_request(path: Path, digest: str):
    try:
        atomic_write(path, json.dumps({"request_hash": digest, "status": "started"}).encode())
        return None
    except FileExistsError:
        receipt = json.loads(path.read_bytes())
        if receipt["request_hash"] != digest:
            raise AppError(409, "idea_request_conflict", "该生成编号关联了其他要求") from None
        if receipt.get("status") != "completed":
            raise AppError(409, "idea_pending", "生成结果尚未确认，已阻止重复请求") from None
        if fingerprint(receipt["collection"]) != receipt["digest"]:
            raise AppError(409, "bad_receipt", "生成回执摘要不符") from None
        return receipt


async def generate(sessions, provider: Gateway, body: Generate) -> dict:
    # There is no game/task to bill before ideation. Use an exclusive per-request receipt
    # so browser retries and server restarts cannot submit an ambiguous generation twice.
    model = provider.model_for(False)
    digest = fingerprint(body.model_dump(mode="json"))
    path = checked(provider.settings.data_root, f"catalog/requests/{body.request_id}.json")
    prior = await asyncio.to_thread(_open_request, path, digest)
    if prior:
        return await asyncio.to_thread(_save_generation, sessions, body, prior)
    messages = prompt(
        "你是独立 H5 游戏设计师。用中文构思原创单机小游戏，避免已有游戏、角色、商标或音乐的复制。"
        "每条包含简短标题、具体玩家操作、反馈、输赢和重开方式。标签描述玩法或交互。主题只作为创意素材。",
        f"返回恰好 {body.count} 条机制不同的创意。主题为 "
        + json.dumps(body.topic, ensure_ascii=False),
    )
    reply = await provider.complete(
        messages, schema=Collection, operation_id=body.request_id, max_tokens=6000
    )
    collection = reply.parse(Collection)
    if (
        len(collection.ideas) != body.count
        or len({d.title for d in collection.ideas}) != body.count
    ):
        raise AppError(502, "idea_count", "模型未按要求提供足够的独立创意")
    payload = collection.model_dump(mode="json")
    receipt = {
        "status": "completed",
        "collection": payload,
        "digest": fingerprint(payload),
        "request_hash": digest,
        "origin": {
            "model": model,
            "request_hash": digest,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "provider_id": reply.provider_id,
        },
    }
    await asyncio.to_thread(
        atomic_write, path, json.dumps(receipt, ensure_ascii=False).encode(), replace=True
    )
    return await asyncio.to_thread(_save_generation, sessions, body, receipt)
