"""Private, verified asset previews. Only explicit usage declarations enable imports."""

import base64
import io
import wave
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import Field
from sqlalchemy import Text, cast, or_, select

from app.ai.gateway import Record
from app.api.dependencies import sessions_for
from app.db.models import Asset, Build, BuildAsset, Operation
from app.errors import AppError
from app.production.assets import original, store_bytes
from app.production.media import decode_image

router = APIRouter(prefix="/assets", tags=["assets"])


@router.get("")
def catalog(
    request: Request,
    q: str = Query("", max_length=100),
    limit: int = Query(24, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    query = select(
        Asset, Operation.result["spec"]["description"].astext.label("description")
    ).outerjoin(Operation, Operation.id == Asset.operation_id)
    if q.strip():
        query = query.where(
            or_(
                Asset.source.icontains(q, autoescape=True),
                cast(Asset.id, Text).startswith(q, autoescape=True),
                Operation.result["spec"]["description"].astext.icontains(q, autoescape=True),
            )
        )
    with sessions_for(request)() as db:
        rows = db.execute(
            query.order_by(Asset.created_at.desc(), Asset.id).offset(offset).limit(limit + 1)
        ).all()
        usage = {a.id: [] for a, _ in rows}
        for pair, build in db.execute(
            select(BuildAsset, Build)
            .join(Build, Build.id == BuildAsset.build_id)
            .where(BuildAsset.asset_id.in_(usage))
            .order_by(Build.created_at.desc())
        ):
            usage[pair.asset_id].append(
                {
                    "task_id": build.task_id,
                    "version": build.version_no,
                    "path": pair.package_path,
                    "build_id": build.id,
                }
            )
        return {
            "items": [
                {
                    "id": a.id,
                    "source": a.source,
                    "description": description,
                    "terms": a.usage_terms,
                    "permitted": a.permitted,
                    "digest": a.digest,
                    "type": "wav" if a.path.endswith(".wav") else "png",
                    "uses": usage[a.id],
                    "created_at": a.created_at,
                }
                for a, description in rows[:limit]
            ],
            "more": len(rows) > limit,
        }


class Upload(Record):
    source: str = Field(min_length=1, max_length=200)
    terms: str = Field(min_length=1, max_length=1000)
    permitted: Literal[True]
    content: str = Field(min_length=1, max_length=11_184_812)


def _normalize(payload: Upload):
    try:
        data = base64.b64decode(payload.content, validate=True)
        if len(data) > 8 * 1024 * 1024:
            raise AppError(413, "asset_size", "素材体积不能超过 8 MiB")
        if not data.startswith(b"RIFF"):
            return decode_image(data), "png"
        with wave.open(io.BytesIO(data)) as reader:
            ch, width, rate, count, compression, _ = reader.getparams()
            if (
                ch not in (1, 2)
                or width != 2
                or not 8000 <= rate <= 96000
                or not 0 < count <= rate * 15
                or compression != "NONE"
            ):
                raise ValueError
            pcm = reader.readframes(count)
            if len(pcm) != count * width * ch:
                raise ValueError
            cleaned = io.BytesIO()
            with wave.open(cleaned, "wb") as writer:
                writer.setparams(reader.getparams())
                writer.writeframes(pcm)
            return cleaned.getvalue(), "wav"
    except (ValueError, EOFError, wave.Error) as error:
        raise AppError(
            422, "asset_format", "请上传有效图片或不超过 15 秒的 16 位 PCM WAV 音效"
        ) from error


@router.post("")
def upload(request: Request, body: Upload):
    data, suffix = _normalize(body)
    path, digest = store_bytes(request.app.state.settings.data_root, data, suffix)
    with sessions_for(request).begin() as db:
        row = db.scalar(
            select(Asset).where(
                Asset.digest == digest,
                Asset.source == body.source,
                Asset.usage_terms == body.terms,
                Asset.permitted,
            )
        )
        if not row:
            row = Asset(
                source=body.source, path=path, digest=digest, usage_terms=body.terms, permitted=True
            )
            db.add(row)
            db.flush()
        return {"id": row.id, "digest": digest}


@router.get("/{asset_id}/file")
def file(request: Request, asset_id: UUID):
    with sessions_for(request)() as db:
        item = db.get(Asset, asset_id)
        if not item:
            raise AppError(404, "asset_not_found", "素材不存在")
    path = original(request.app.state.settings.data_root, item)
    return FileResponse(
        path,
        media_type="image/png" if path.suffix == ".png" else "audio/wav",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"},
    )
