"""Seal a complete per-build report after all browser and visual evidence is durable."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Build, Plan, TestCase, TestResult, TestRun
from app.errors import AppError
from app.harness.context import Context, StepResult, authorized
from app.harness.files import atomic_write, checked, fingerprint, sha
from app.harness.trials import Trial
from app.production.brief import encode
from app.production.spec import FrozenPlan


def report_folder(ctx: Context, report_id: UUID):
    return checked(ctx.settings.data_root, f"games/{ctx.game_id}/evidence/{report_id}")


def _write(folder, name, obj):
    data = encode(obj).encode()
    atomic_write(checked(folder, name), data)
    return sha(data)


def frozen_contract(db: Session, plan: Plan | None, build: Build, scope: str) -> FrozenPlan:
    """Pin the same required scenarios for initial acceptance and independent replay."""
    if (
        not plan
        or not plan.frozen_at
        or build.plan_id != plan.id
        or build.task_id != plan.task_id
        or build.req_no != plan.req_no
    ):
        raise AppError(409, "case_mismatch", "构建与任务或冻结方案不一致")
    spec = FrozenPlan.model_validate(plan.body)
    cases = {
        c.case_key: c.scenario
        for c in db.scalars(
            select(TestCase).where(
                TestCase.plan_id == plan.id, TestCase.required, TestCase.scope.in_(("all", scope))
            )
        )
    }
    if cases != dict(spec.cases()):
        raise AppError(409, "case_mismatch", "冻结用例与方案不符，需复核")
    return spec


def validated_contract(ctx: Context, build: Build) -> FrozenPlan:
    if (
        build.game_id != ctx.game_id
        or build.task_id != ctx.claim.task_id
        or build.req_no != ctx.claim.req_no
    ):
        raise AppError(409, "case_mismatch", "构建与当前任务或需求不一致")
    scope = "package" if ctx.claim.stage == "verify" else ctx.claim.phase
    with ctx.sessions() as db:
        return frozen_contract(db, ctx.plan, build, scope)


def seal(ctx: Context, report_id: UUID, trial: Trial, observed_digest: str) -> StepResult:
    build = ctx.candidate
    if build.digest != observed_digest:
        raise AppError(409, "report_digest", "实测摘要与构建不符，不能绑定验收报告")
    scope = "package" if ctx.claim.stage == "verify" else ctx.claim.phase
    plan = validated_contract(ctx, build)
    cases = dict(plan.cases())
    folder = report_folder(ctx, report_id)
    if folder != trial.root or set(trial.results) - cases.keys():
        raise AppError(409, "trial_mismatch", "证据路径或用例不属于当前报告")
    for key in cases:
        if key not in trial.results:
            trial.results[key] = {
                "actual": {"failures": ["未执行，见阻断原因"], "checks": [], "actions": []},
                "outcome": "unknown",
            }
            if not trial.blockers:
                trial.fail(key, "缺少必测用例的实测记录", "review")
    if not trial.blockers and any(row["outcome"] != "pass" for row in trial.results.values()):
        trial.fail("play", "存在未通过的必测项，缺少阻断说明", "review")
    if not trial.blockers and plan.attraction:
        motion = trial.environment.get("motion", {})
        comparison = trial.environment.get("comparison", {})
        if (
            motion.get("build_id") != str(build.id)
            or motion.get("digest") != build.digest
            or (
                plan.motion_base
                and (
                    comparison.get("baseline") != str(plan.motion_base)
                    or trial.environment.get("baseline", {}).get("build_id")
                    != str(plan.motion_base)
                )
            )
        ):
            trial.fail("play", "缺少绑定到当前构建及指定基线的三维轨迹", "review")
    if not trial.blockers and (
        trial.environment.get("visual", {}).get("outcome") != "pass" or not trial.media
    ):
        trial.fail("play", "缺少有效的关键画面判断", "review")
    rows = []
    for key, result in trial.results.items():
        filename = f"{key}.json"
        payload = {
            "expected": cases[key],
            "build_id": str(build.id),
            "digest": build.digest,
            "case": key,
            **result,
        }
        case_hash = _write(folder, filename, payload)
        actual = result["actual"]
        summary = {k: v for k, v in actual.items() if k not in ("actions", "repeat_runs")}
        if "repeat_runs" in actual:
            summary["repeat_count"] = len(actual["repeat_runs"])
        summary.update(evidence_digest=case_hash, action_count=len(actual.get("actions", [])))
        rows.append(
            TestResult(
                test_run_id=report_id,
                case_key=key,
                plan_id=ctx.plan.id,
                outcome=result["outcome"],
                actual=summary,
                evidence_path=(folder / filename).relative_to(ctx.settings.data_root).as_posix(),
            )
        )
    record = {
        "id": str(report_id),
        "build_id": str(build.id),
        "run_id": str(ctx.claim.run_id),
        "scope": scope,
        "digest": observed_digest,
        "environment": trial.environment,
        "blockers": trial.blockers,
        "cases": {row.case_key: row.actual["evidence_digest"] for row in rows},
    }
    digest = _write(folder, "report.json", record)
    relative = (folder / "report.json").relative_to(ctx.settings.data_root).as_posix()
    with ctx.sessions.begin() as db:
        task = authorized(db, ctx.claim)
        if task.candidate_build_id != build.id:
            raise AppError(409, "candidate_changed", "测试对象已变更")
        report = TestRun(
            id=report_id,
            task_id=task.id,
            req_no=task.req_no,
            run_id=ctx.claim.run_id,
            plan_id=ctx.plan.id,
            build_id=build.id,
            observed_digest=observed_digest,
            scope=scope,
            environment={**trial.environment, "report_digest": digest},
            blockers=trial.blockers,
            report_path=relative,
        )
        db.add(report)
        db.flush()
        db.add_all(rows)
        db.flush()
        report.sealed_at = datetime.now(UTC)
    data = {"report_id": str(report_id), "build_id": str(build.id), "cases": len(rows)}
    if not trial.blockers:
        return StepResult(
            outcome="pass",
            summary=f"v{build.version_no} 的 {len(rows)} 项浏览器用例及画面验证通过",
            data=data,
            evidence=[relative],
        )
    kinds = {v["kind"] for v in trial.blockers}
    branch = (
        "review"
        if "review" in kinds
        else "repair_assets"
        if "assets" in kinds
        else "repair_code"
        if "code" in kinds
        else "repair_package"
    )
    if scope == "package" and branch in {"repair_assets", "repair_code"}:
        data["base_build_id"] = str(build.source_preview_id)
    issues = [f"{v['case']} · {v['reason']}" for v in trial.blockers]
    data["failure_key"] = fingerprint(
        {
            "branch": branch,
            "cases": [
                (
                    k,
                    [
                        (t["target"], t["kind"], t["observed"])
                        for t in result["actual"].get("checks", [])
                        if not t["ok"]
                    ],
                )
                for k, result in trial.results.items()
                if result["outcome"] != "pass"
            ],
            "blocks": sorted({(b["case"], b["kind"]) for b in trial.blockers}),
        }
    )
    return StepResult(
        outcome=branch,
        summary=f"v{build.version_no} 发现 {len(issues)} 个阻断项，{issues[0]}"[:1700],
        issues=issues[:30],
        data=data,
        evidence=[relative],
    )
