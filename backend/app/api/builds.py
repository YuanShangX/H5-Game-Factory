"""Resolve version ids via the task's game. No arbitrary file paths are accepted."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import Field, model_validator
from sqlalchemy import select

from app.ai.gateway import Record
from app.api.dependencies import sessions_for
from app.db.continuation import continue_game
from app.db.models import Asset, Build, BuildAsset, Plan, Task
from app.db.publication import published_builds
from app.errors import AppError
from app.harness.files import checked, fingerprint, manifest
from app.harness.project import compare
from app.production.builds import preview_path
from app.production.releases import cached_site, load_product, materials, verify_materials
from app.runtime import active_settings, budget_values

router = APIRouter(prefix="/tasks/{task_id}/builds", tags=["builds"])


def visible(db, task_id: UUID, build_id: UUID) -> Build:
    build = db.scalar(
        published_builds()
        .join(Task, Task.game_id == Build.game_id)
        .where(Task.id == task_id, Build.id == build_id)
    )
    if not build:
        raise AppError(404, "build_missing", "游戏版本不可用")
    return build


@router.get("/{build_id}/preview")
def preview(request: Request, task_id: UUID, build_id: UUID):
    root = request.app.state.settings.data_root
    with sessions_for(request)() as db:
        build = visible(db, task_id, build_id)
        if db.scalar(
            select(Asset.id)
            .join(BuildAsset)
            .where(BuildAsset.build_id == build.id, ~Asset.permitted)
            .limit(1)
        ):
            raise AppError(409, "asset_forbidden", "构建包含不可用的素材")
    if build.kind == "zip":
        product = load_product(sessions_for(request), root, build.id)
        folder = cached_site(root, product)
        site_digest = fingerprint(product.files)
    else:
        folder = preview_path(root, build)
        site_digest = build.digest
    return {
        "url": request.app.state.preview_host.expose(folder, site_digest),
        "digest": build.digest,
        "version": build.version_no,
    }


@router.get("/{build_id}/details")
def details(request: Request, task_id: UUID, build_id: UUID, before: UUID | None = None):
    root = request.app.state.settings.data_root
    with sessions_for(request)() as db:
        build = visible(db, task_id, build_id)
        parent = visible(db, task_id, before) if before else None
        plan = db.get(Plan, build.plan_id)
        source = db.get(Build, build.source_preview_id) if build.kind == "zip" else build
        media = [
            {
                "id": row.asset_id,
                "path": row.package_path,
                "digest": asset.digest,
                "permitted": asset.permitted,
                "terms": asset.usage_terms,
            }
            for row, asset in db.execute(
                select(BuildAsset, Asset)
                .join(Asset)
                .where(BuildAsset.build_id == build.id)
                .order_by(BuildAsset.package_path)
            )
        ]
    if parent:
        diff = compare(root, build.game_id, parent.git_commit, build.git_commit)
    else:
        path = checked(root, f"games/{build.game_id}/changes/{source.run_id}.diff")
        diff = path.read_text(encoding="utf-8") if path.is_file() else None
    return {
        "version": build.version_no,
        "plan": plan.body,
        "digest": build.digest,
        "commit": build.git_commit,
        "assets": media,
        "diff": diff[:150000] if diff is not None else None,
        "truncated": bool(diff and len(diff) > 150000),
    }


class Continuation(Record):
    batch_id: UUID
    instruction: str = Field(min_length=1, max_length=12000)
    locked: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(
        default_factory=list, max_length=50
    )
    mode: Literal["interactive", "automatic", "staged"] = "interactive"
    gates: list[Literal["plan", "test"]] = Field(default_factory=list, max_length=2)
    budget: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=6)
    currency: str = Field(default="TOK", pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def correct_mode(self):
        if (self.mode == "staged") != bool(self.gates) or len(set(self.gates)) != len(self.gates):
            raise ValueError("请选择有效的精修确认节点")
        return self


@router.post("/{build_id}/continue")
def resume_from(request: Request, task_id: UUID, build_id: UUID, body: Continuation):
    sessions = sessions_for(request)
    root = request.app.state.settings.data_root
    with sessions() as db:
        build = visible(db, task_id, build_id)
        assets = materials(db, build)
    if build.kind == "zip":
        load_product(sessions, root, build.id)
    else:
        verify_materials(root, assets, manifest(preview_path(root, build)))
    with sessions.begin() as db:
        new_id = continue_game(
            db, build_id, **budget_values(body, active_settings(request.app.state.settings))
        )
    return {"id": new_id, "batch_id": body.batch_id, "base_build_id": build_id}
