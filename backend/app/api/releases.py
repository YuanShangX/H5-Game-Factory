"""Only accepted versions are public to the local workbench."""

from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import func, select

from app.ai.gateway import Record
from app.api.dependencies import sessions_for
from app.db.models import Build, Event, Game, Plan, Release, Task, TestRun
from app.db.tasks import FINAL, _event
from app.errors import AppError
from app.harness.files import fingerprint
from app.production.releases import cached_site, load_product

router = APIRouter(prefix="/releases", tags=["releases"])


@router.get("")
def library(
    request: Request,
    q: str = Query("", max_length=160),
    game_id: UUID | None = None,
    build_id: UUID | None = None,
    latest: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(24, ge=1, le=100),
):
    if "\x00" in q:
        raise AppError(422, "bad_search", "搜索词无效")
    opened = (
        select(func.count())
        .select_from(Event)
        .where(Event.task_id == Build.task_id, Event.kind == "release.opened")
        .correlate(Build)
        .scalar_subquery()
    )
    active = (
        select(Task.id)
        .where(Task.game_id == Game.id, Task.status.not_in(FINAL))
        .correlate(Game)
        .scalar_subquery()
    )
    stmt = (
        select(Release, Build, Game, Plan, TestRun, opened, active)
        .select_from(Release)
        .join(Build, Build.id == Release.build_id)
        .join(Game, Game.id == Build.game_id)
        .join(Plan, Plan.id == Build.plan_id)
        .join(TestRun, TestRun.id == Release.test_run_id)
    )
    if q.strip():
        stmt = stmt.where(Game.title.icontains(q.strip(), autoescape=True))
    if game_id:
        stmt = stmt.where(Game.id == game_id)
    if build_id:
        stmt = stmt.where(Release.build_id == build_id)
    if latest:
        stmt = stmt.where(Game.accepted_build_id == Release.build_id)
    with sessions_for(request)() as db:
        rows = db.execute(
            stmt.order_by(Release.accepted_at.desc(), Release.build_id)
            .offset(offset)
            .limit(limit + 1)
        ).all()
    items = []
    for release, build, game, plan, report, plays, active_id in rows[:limit]:
        env = report.environment
        devices = env.get("devices", {})
        items.append(
            {
                "id": build.id,
                "game_id": game.id,
                "title": game.title,
                "version": build.version_no,
                "task_id": build.task_id,
                "active_task_id": active_id,
                "is_current": game.accepted_build_id == build.id,
                "engine": plan.body.get("engine"),
                "concept": plan.body.get("concept"),
                "controls": plan.body.get("controls"),
                "accepted_at": release.accepted_at,
                "commit": build.git_commit,
                "digest": build.digest,
                "report_id": report.id,
                "source_preview_id": build.source_preview_id,
                "source_test_run_id": build.source_test_run_id,
                "zip_bytes": env.get("archive", {}).get("bytes"),
                "files": sorted(env.get("archive", {}).get("files", {})),
                "devices": len(devices),
                "p95_ms": max((v.get("p95_frame_ms") or 0 for v in devices.values()), default=None),
                "local_opens": plays,
                "visual": env.get("visual", {}).get("observation"),
            }
        )
    return {"items": items, "more": len(rows) > limit}


class PlayRequest(Record):
    request_id: UUID


@router.post("/{build_id}/play")
def play(request: Request, build_id: UUID, body: PlayRequest):
    sessions = sessions_for(request)
    root = request.app.state.settings.data_root
    product = load_product(sessions, root, build_id)
    site = cached_site(root, product)
    url = request.app.state.preview_host.expose(site, fingerprint(product.files))
    with sessions.begin() as db:
        task = db.get(Task, product.build.task_id, with_for_update=True)
        if not db.scalar(
            select(Event.seq).where(
                Event.task_id == task.id,
                Event.kind == "release.opened",
                Event.payload["request_id"].astext == str(body.request_id),
            )
        ):
            _event(
                db,
                task,
                "release.opened",
                build_id=str(build_id),
                request_id=str(body.request_id),
                summary=f"工作台打开成品 v{product.build.version_no}",
            )
    return {"url": url, "version": product.build.version_no}


@router.get("/{build_id}/download")
def download(request: Request, build_id: UUID):
    product = load_product(sessions_for(request), request.app.state.settings.data_root, build_id)
    with sessions_for(request)() as db:
        title = db.get(Game, product.build.game_id).title
    version = product.build.version_no
    safe = "".join(c for c in title if c.isalnum() or c in "-_")[:48] or "H5"
    filename = quote(f"{safe}-v{version}.zip", safe="")
    return Response(
        content=product.raw,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=game-v{version}.zip; filename*=UTF-8''{filename}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Content-SHA256": product.build.digest,
        },
    )
