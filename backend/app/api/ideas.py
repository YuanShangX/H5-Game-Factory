"""Search canonical ideas without counting a multi-source idea more than once."""

import asyncio
import re
from dataclasses import asdict
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, or_, select

from app.ai.gateway import Gateway
from app.api.dependencies import sessions_for
from app.catalog import Generate, Manual, Tags, create_manual, generate
from app.db.ideas import import_data
from app.db.models import Game, Idea, IdeaSource, Task
from app.errors import AppError
from app.runtime import active_settings

router = APIRouter(prefix="/ideas", tags=["ideas"])


@router.get("")
def search(
    request: Request,
    q: str = Query("", max_length=160),
    kind: Literal["manual", "ai", "json", "csv"] | None = None,
    tag: str = Query("", max_length=24),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    stmt = select(Idea)
    src = select(IdeaSource.idea_id).where(IdeaSource.idea_id == Idea.id)
    if kind:
        stmt = stmt.where(src.where(IdeaSource.source_kind == kind).exists())
    if tag:
        stmt = stmt.where(Idea.tags.contains([tag]))
    q = q.strip()
    if q:
        if "\x00" in q:
            raise AppError(422, "bad_search", "搜索词无效")
        stmt = stmt.where(
            or_(
                Idea.description.icontains(q, autoescape=True),
                Idea.tags.contains([q]),
                src.where(IdeaSource.source_no == q).exists(),
            )
        )
    with sessions_for(request).begin() as db:
        total = db.scalar(select(func.count()).select_from(stmt.subquery()))
        items = list(
            db.scalars(
                stmt.order_by(Idea.created_at.desc(), Idea.title, Idea.id)
                .offset(offset)
                .limit(limit)
            )
        )
        ids = [row.id for row in items]
        sources = {key: [] for key in ids}
        for row in db.scalars(
            select(IdeaSource)
            .where(IdeaSource.idea_id.in_(ids))
            .order_by(IdeaSource.imported_at, IdeaSource.source_no)
        ):
            sources[row.idea_id].append(
                {
                    "no": row.source_no,
                    "kind": row.source_kind,
                    "prior_uses": row.prior_uses,
                    "filename": row.origin.get("filename"),
                    "model": row.origin.get("model"),
                    "key": row.source_key,
                    "imported_at": row.imported_at,
                }
            )
        counts = dict(
            db.execute(
                select(Game.idea_id, func.count(Task.id))
                .join(Task, Task.game_id == Game.id)
                .where(Game.idea_id.in_(ids))
                .group_by(Game.idea_id)
            ).all()
        )
        return {
            "total": total,
            "items": [
                {
                    "id": r.id,
                    "title": r.title,
                    "description": r.description,
                    "tags": r.tags,
                    "sources": sources[r.id],
                    "uses": counts.get(r.id, 0),
                    "created_at": r.created_at,
                }
                for r in items
            ],
        }


@router.get("/tags")
def tags(request: Request):
    with sessions_for(request).begin() as db:
        return sorted(db.scalars(select(func.unnest(Idea.tags)).distinct()))


def _grams(value: str) -> set[str]:
    chars = re.sub(r"[\W_]", "", value.casefold())[:700]
    return {chars[n : n + 2] for n in range(max(1, len(chars) - 1))}


@router.get("/{key}/related")
def related(request: Request, key: UUID):
    with sessions_for(request).begin() as db:
        original = db.get(Idea, key)
        if not original:
            raise AppError(404, "idea_missing", "创意不存在")
        base = _grams(original.description)
        results = []
        for row in db.execute(select(Idea.id, Idea.title, Idea.description).where(Idea.id != key)):
            tokens = _grams(row.description)
            score = len(base & tokens) / max(1, len(base | tokens))
            if score >= 0.1:
                results.append({"id": row.id, "title": row.title, "similarity": round(score, 3)})
        return sorted(results, key=lambda x: -x["similarity"])[:5]


@router.post("/manual")
def manual(request: Request, body: Manual):
    if not body.description.strip():
        raise AppError(422, "blank_idea", "创意描述不能为空")
    with sessions_for(request).begin() as db:
        return create_manual(db, body)


@router.post("/{key}/tags")
def edit_tags(request: Request, key: UUID, body: Tags):
    with sessions_for(request).begin() as db:
        idea = db.get(Idea, key, with_for_update=True)
        if not idea:
            raise AppError(404, "idea_missing", "创意不存在")
        idea.tags = list(dict.fromkeys(body.tags))
        return {"tags": idea.tags}


@router.post("/generate")
async def generate_ideas(request: Request, body: Generate):
    return await generate(
        sessions_for(request), Gateway(active_settings(request.app.state.settings)), body
    )


@router.post("/import")
async def upload(request: Request, filename: str = Query(min_length=1, max_length=200)):
    if Path(filename).name != filename or "\\" in filename or "\x00" in filename:
        raise AppError(422, "bad_filename", "请选择 CSV 或 JSON 文件")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8 * 1024 * 1024:
            raise AppError(413, "import_limit", "导入文件不能大于 8 MiB")
        body.extend(chunk)
    sessions = sessions_for(request)

    def insert():
        try:
            with sessions.begin() as db:
                return asdict(import_data(db, filename, bytes(body)))
        except (ValueError, RecursionError) as error:
            raise AppError(422, "invalid_catalog", str(error)[:180]) from None

    return await asyncio.to_thread(insert)
