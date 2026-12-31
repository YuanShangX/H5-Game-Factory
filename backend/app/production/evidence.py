"""Resolve sealed, database-bound evidence. No user-supplied filesystem locations."""

import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from app.db.models import TestResult, TestRun
from app.errors import AppError
from app.harness.files import checked, sha


def read_bytes(folder: Path, name: str, digest: str, limit: int = 5_000_000) -> bytes:
    try:
        path = checked(folder, name)
        if path.stat().st_size <= limit:
            data = path.read_bytes()
            if sha(data) == digest:
                return data
    except OSError:
        pass
    raise AppError(409, "evidence_missing", "验收原件缺失、过大或摘要不匹配")


def read_json(folder, name, digest):
    try:
        return json.loads(read_bytes(folder, name, digest))
    except (ValueError, TypeError) as exc:
        raise AppError(409, "invalid_evidence", "无法解析验收记录") from exc


def verify_report(root: Path, game_id: UUID, report: TestRun, results: list[TestResult]) -> dict:
    folder = checked(root, f"games/{game_id}/evidence/{report.id}")
    manifest = read_json(folder, "report.json", report.environment.get("report_digest"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("id") != str(report.id)
        or manifest.get("build_id") != str(report.build_id)
        or manifest.get("run_id") != str(report.run_id)
        or manifest.get("scope") != report.scope
        or manifest.get("blockers") != report.blockers
        or manifest.get("environment")
        != {k: v for k, v in report.environment.items() if k != "report_digest"}
        or manifest.get("digest") != report.observed_digest
        or not report.sealed_at
        or not results
        or any(r.test_run_id != report.id or r.plan_id != report.plan_id for r in results)
        or manifest.get("cases") != {r.case_key: r.actual.get("evidence_digest") for r in results}
    ):
        raise AppError(409, "invalid_evidence", "实测证据与当前报告不一致")
    for row in results:
        payload = read_json(folder, row.case_key + ".json", row.actual["evidence_digest"])
        if not isinstance(payload, dict) or (
            payload.get("build_id") != str(report.build_id)
            or payload.get("digest") != report.observed_digest
            or payload.get("case") != row.case_key
            or payload.get("outcome") != row.outcome
            or not isinstance(payload.get("actual"), dict)
            or {k: v for k, v in payload["actual"].items() if k not in {"actions", "repeat_runs"}}
            != {
                k: v
                for k, v in row.actual.items()
                if k not in {"evidence_digest", "action_count", "repeat_count"}
            }
            or len(payload["actual"].get("repeat_runs", [])) != row.actual.get("repeat_count", 0)
            or len(payload["actual"].get("actions", [])) != row.actual.get("action_count")
        ):
            raise AppError(409, "invalid_evidence", "实测明细与当前报告不一致")
        frame = row.actual.get("screenshot")
        if frame:
            read_bytes(folder, frame["file"], frame["digest"])
    for key in ("motion", "baseline"):
        item = report.environment.get(key)
        if not item:
            continue
        trace = read_json(folder, key + ".json", item["trace_digest"])
        if (
            not isinstance(trace, dict)
            or trace.get("frames") != item["frames"]
            or trace.get("build_id") != item["build_id"]
            or trace.get("digest") != item["digest"]
            or len(trace.get("samples", [])) != item["samples"]
            or len(trace.get("inputs", [])) != item["inputs"]
            or (
                key == "motion"
                and (
                    item["build_id"] != str(report.build_id)
                    or item["digest"] != report.observed_digest
                )
            )
        ):
            raise AppError(409, "motion_evidence", "三维轨迹与实测版本不一致")
        for frame in item["frames"].values():
            read_bytes(folder, frame["file"], frame["digest"])
    return manifest


def repair_context(ctx) -> tuple[list[dict], list[bytes]]:
    report_id = ctx.resume.get("failed_report_id")
    if not report_id:
        return [], []
    with ctx.sessions() as db:
        report = db.get(TestRun, UUID(report_id))
        if (
            not report
            or report.task_id != ctx.claim.task_id
            or report.req_no != ctx.claim.req_no
            or report.plan_id != ctx.plan.id
            or not report.sealed_at
        ):
            raise AppError(409, "failure_mismatch", "失败报告与当前需求不符")
        results = list(
            db.scalars(
                select(TestResult)
                .where(TestResult.test_run_id == report.id)
                .order_by(TestResult.case_key)
            )
        )
    root = ctx.settings.data_root
    verify_report(root, ctx.game_id, report, results)
    folder = checked(root, f"games/{ctx.game_id}/evidence/{report.id}")
    cases = []
    images = []
    ordered = sorted(
        results,
        key=lambda r: (
            r.outcome == "pass",
            not r.case_key.startswith(("play", "finish")),
            r.case_key,
        ),
    )
    for row in ordered[:6]:
        if row.outcome == "pass" and any(c["outcome"] != "pass" for c in cases):
            continue
        payload = read_json(folder, row.case_key + ".json", row.actual["evidence_digest"])
        actual = payload["actual"]
        actions = [{k: v for k, v in a.items() if k != "points"} for a in actual.get("actions", [])]
        frame = actual.get("screenshot")
        case = {
            "case": row.case_key,
            "outcome": row.outcome,
            "device": payload["expected"]["device"],
            "expected": payload["expected"]["expected"],
            "actions": actions,
            "issues": actual.get("failures", []),
            "landing_error": actual.get("landing_error"),
            "target_xyz": actual.get("target_xyz"),
            "actual_position": {
                k: b["xyz"]
                for k, b in actual.get("motion", {}).get("bodies", {}).items()
                if b.get("state") == "actor"
            },
            "repeated_landings": [v.get("landing_error") for v in actual.get("repeat_runs", [])],
        }
        if frame and len(images) < 4 and ctx.settings.llm_vision_model:
            images.append(read_bytes(folder, frame["file"], frame["digest"]))
            case["screenshot_number"] = len(images)
        cases.append(case)
    return cases, images
