"""Browse sealed observations and verified screenshots without exposing the storage root."""

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy import select, text

from app.api.dependencies import sessions_for
from app.db.models import Build, TestCase, TestResult, TestRun
from app.errors import AppError
from app.harness.files import checked
from app.production.evidence import read_bytes, read_json

router = APIRouter(prefix="/tasks/{task_id}/reports", tags=["reports"])


@router.get("")
def history(request: Request, task_id: UUID, run_id: UUID | None = None):
    reports = (
        select(TestRun, Build)
        .join(Build, Build.id == TestRun.build_id)
        .where(TestRun.task_id == task_id, TestRun.sealed_at.is_not(None))
    )
    if run_id is not None:
        reports = reports.where(TestRun.run_id == run_id)
    with sessions_for(request)() as db:
        rows = db.execute(reports.order_by(TestRun.sealed_at.desc())).all()
        passed = set(
            db.scalars(text("SELECT id FROM passed_tests WHERE task_id=:task"), {"task": task_id})
        )
        return [
            {
                "id": r.id,
                "run_id": r.run_id,
                "version": b.version_no,
                "build_id": b.id,
                "scope": r.scope,
                "req_no": r.req_no,
                "passed": r.id in passed,
                "sealed_at": r.sealed_at,
                "blockers": r.blockers,
                "digest": r.observed_digest,
                "browser": r.environment.get("browser"),
                "offline": r.environment.get("offline"),
                "metrics": {
                    device: {k: v for k, v in metrics.items() if k != "resources"}
                    for device, metrics in r.environment.get("devices", {}).items()
                },
                "resource_bytes": r.environment.get("resource_bytes"),
                "loaded": r.environment.get("loaded", []),
                "visual": r.environment.get("visual"),
                "comparison": r.environment.get("comparison"),
                "motion": r.environment.get("motion"),
                "baseline": r.environment.get("baseline"),
                "archive": r.environment.get("archive"),
            }
            for r, b in rows
        ]


def owned(db, task_id, report_id):
    row = db.execute(
        select(TestRun, Build)
        .join(Build, Build.id == TestRun.build_id)
        .where(TestRun.id == report_id, TestRun.task_id == task_id, TestRun.sealed_at.is_not(None))
    ).one_or_none()
    if not row:
        raise AppError(404, "report_missing", "找不到此任务的已封存报告")
    return row


@router.get("/{report_id}")
def cases(request: Request, task_id: UUID, report_id: UUID):
    with sessions_for(request)() as db:
        report, build = owned(db, task_id, report_id)
        results = db.execute(
            select(TestResult, TestCase)
            .join(TestCase)
            .where(TestResult.test_run_id == report.id)
            .order_by(TestResult.case_key)
        ).all()
    folder = checked(
        request.app.state.settings.data_root, f"games/{build.game_id}/evidence/{report.id}"
    )
    read_json(folder, "report.json", report.environment.get("report_digest"))
    return [
        {"key": r.case_key, "outcome": r.outcome, "expected": c.scenario, "actual": r.actual}
        for r, c in results
    ]


@router.get("/{report_id}/spatial/{version}/{name}")
def spatial(request: Request, task_id: UUID, report_id: UUID, version: str, name: str):
    with sessions_for(request)() as db:
        report, build = owned(db, task_id, report_id)
        item = report.environment.get(version) if version in {"motion", "baseline"} else None
    if not item:
        raise AppError(404, "motion_missing", "此报告没有对应的三维重放")
    folder = checked(
        request.app.state.settings.data_root, f"games/{build.game_id}/evidence/{report.id}"
    )
    trace = read_json(folder, version + ".json", item["trace_digest"])
    if name == "trace":
        return trace
    frame = trace["frames"].get(name)
    if not frame:
        raise AppError(404, "frame_missing", "该时间点没有轨迹截图")
    return Response(
        read_bytes(folder, frame["file"], frame["digest"]),
        media_type="image/png",
        headers={"Cache-Control": "private,no-cache", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/{report_id}/{key}/{kind}")
def evidence(request: Request, task_id: UUID, report_id: UUID, key: str, kind: str):
    with sessions_for(request)() as db:
        report, build = owned(db, task_id, report_id)
        row = db.get(TestResult, (report.id, key))
        if not row or kind not in {"frame", "trace"}:
            raise AppError(404, "case_missing", "未找到用例证据")
    folder = checked(
        request.app.state.settings.data_root, f"games/{build.game_id}/evidence/{report.id}"
    )
    if kind == "trace":
        return read_json(folder, key + ".json", row.actual.get("evidence_digest"))
    frame = row.actual.get("screenshot")
    if not frame:
        raise AppError(404, "screenshot_missing", "该用例没有截图")
    return Response(
        read_bytes(folder, frame["file"], frame["digest"]),
        media_type="image/jpeg",
        headers={"Cache-Control": "private,no-cache", "X-Content-Type-Options": "nosniff"},
    )
