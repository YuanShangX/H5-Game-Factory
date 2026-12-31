"""Stable model inputs shared by the production stages."""

import json
from typing import Annotated

from pydantic import Field
from sqlalchemy import select

from app.db.models import Requirement
from app.harness.context import Context

Note = Annotated[str, Field(min_length=1, max_length=700)]


def encode(data: object) -> str:
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def brief(ctx: Context) -> dict:
    with ctx.sessions() as db:
        history = list(
            db.scalars(
                select(Requirement.user_text)
                .where(
                    Requirement.task_id == ctx.claim.task_id,
                    Requirement.req_no <= ctx.claim.req_no,
                )
                .order_by(Requirement.req_no)
            )
        )
    return {
        "idea": ctx.idea,
        "requests": history[1:] if history and history[0] == ctx.idea else history,
        "locked": ctx.requirement.constraints_json,
        "devices": ["手机竖屏触摸", "桌面浏览器鼠标"],
        "runtime": "离线资源、HTTP 运行的单机 H5，TypeScript、Canvas 2D 或 Three.js、程序图形与音效",
        "batch_budget": ctx.resume.get(
            "prompt_budget", str(ctx.batch.budget) if ctx.batch.budget is not None else None
        ),
        "budget_unit": ctx.batch.currency or "TOK",
    }
