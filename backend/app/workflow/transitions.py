"""Validate stage-specific evidence, then commit the branch and its event together."""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.models import Asset, Batch, Build, Decision, Plan, Run, Task, TestCase
from app.db.publication import accept_release, publish_preview
from app.db.tasks import FINAL, Claim, _end_run, _event, _needs_reconciliation
from app.errors import AppError
from app.harness.context import Obsolete, StepResult, authorized
from app.production.assets import Reference, applicable
from app.production.spec import FrozenPlan

ROUTES = {
    "evaluate": {"recommend": "plan", "skip": "skipped"},
    "plan": {"ready": "assets"},
    "assets": {"ready": "develop"},
    "develop": {"ready": "test", "repair_code": "develop", "repair_assets": "assets"},
    "test": {"pass": "judge", "repair_code": "develop", "repair_assets": "assets"},
    "judge": {"polish": "plan", "adjust": "plan", "shelve": "shelved"},
    "package": {"ready": "verify", "repair_package": "package"},
    "verify": {
        "pass": "delivered",
        "repair_package": "package",
        "repair_code": "develop",
        "repair_assets": "assets",
    },
}


def destination(stage: str, phase: str, outcome: str) -> str:
    if outcome == "review":
        return "needs_review"
    target = ROUTES.get(stage, {}).get(outcome)
    if (
        not target
        or (stage in {"package", "verify"} and phase != "polish")
        or (stage == "judge" and phase != "prototype")
    ):
        raise AppError(409, "invalid_outcome", "当前阶段不接受此执行结论")
    if stage == "test" and outcome == "pass" and phase == "polish":
        return "package"
    return target


def next_on_success(task: Task, batch: Batch) -> dict[str, str] | None:
    """Describe the conditional next step without predicting a verdict or advancing the task."""
    if task.status in FINAL or task.status in {"paused", "needs_review"}:
        return None
    saved = task.resume_data
    if saved.get("gate_thread") and saved.get("next_stage"):
        return {
            "when": "approved" if saved.get("approved") else "confirmation",
            "target": saved["next_stage"],
        }
    if task.stage == "judge":
        # Until an actual verdict exists, there may not be a next stage.
        return None
    if task.stage == "evaluate":
        return {"when": "admission", "target": destination("evaluate", task.phase, "recommend")}
    if batch.mode == "staged" and task.stage in batch.gates:
        return {"when": "success", "target": "waiting_approval"}
    outcome = "pass" if task.stage in {"test", "verify"} else "ready"
    return {"when": "success", "target": destination(task.stage, task.phase, outcome)}


def _id(result: StepResult, name: str) -> UUID:
    try:
        return UUID(str(result.data[name]))
    except (ValueError, KeyError):
        raise AppError(409, "missing_evidence", "缺少有效的阶段产物编号") from None


def _require(condition):
    if not condition:
        raise AppError(409, "missing_evidence", "当前阶段证据不完整或与执行版本不符")


def _check(db: Session, task: Task, run: Run, result: StepResult):
    if result.outcome == "review":
        return
    if result.outcome.startswith("repair_"):
        _require(result.issues and result.evidence)
        return
    if task.stage in {"evaluate", "judge"}:
        _require(result.data.get("evidence"))
        if task.stage == "judge":
            evidence = result.data["evidence"]
            _require(
                task.candidate_build_id
                and evidence.get("build_id") == str(task.candidate_build_id)
                and evidence.get("report_id") == task.resume_data.get("test_report_id")
                and db.scalar(
                    text(
                        "SELECT id FROM passed_tests WHERE build_id=:build AND id=:id AND scope='prototype'"
                    ),
                    {"build": task.candidate_build_id, "id": evidence.get("report_id")},
                )
            )
        db.add(
            Decision(
                run_id=run.id,
                kind="selection" if task.stage == "evaluate" else "prototype",
                outcome=result.outcome,
                rationale=result.summary,
                evidence=result.data["evidence"],
            )
        )
    elif task.stage == "plan":
        plan = db.get(Plan, _id(result, "plan_id"))
        _require(
            plan
            and plan.run_id == run.id
            and plan.task_id == task.id
            and plan.req_no == task.req_no
            and plan.frozen_at
        )
        keys = set(
            db.scalars(
                select(TestCase.case_key).where(
                    TestCase.plan_id == plan.id, TestCase.required, TestCase.scope == "all"
                )
            )
        )
        _require({"load", "play", "finish", "restart"} <= keys)
        task.plan_id = plan.id
        task.candidate_build_id = None
    elif task.stage == "assets":
        _require(task.plan_id and isinstance(result.data.get("assets"), list))
        _require(_id(result, "plan_id") == task.plan_id)
        frozen = FrozenPlan.model_validate(db.get(Plan, task.plan_id).body)
        expected = applicable(frozen, task.phase)
        refs = [Reference.model_validate(v) for v in result.data["assets"]]
        _require([r.key for r in refs] == [item.key for item in expected])
        for ref in refs:
            asset = db.get(Asset, ref.id)
            _require(
                asset
                and asset.permitted
                and asset.digest == ref.digest
                and ref.path == f"assets/{ref.key}." + asset.path.rsplit(".", 1)[-1]
            )
    elif task.stage in {"develop", "package"}:
        build = db.get(Build, _id(result, "build_id"))
        _require(
            build
            and build.run_id == run.id
            and build.plan_id == task.plan_id
            and build.game_id == task.game_id
            and build.kind == ("preview" if task.stage == "develop" else "zip")
            and (build.boot_ok or build.kind == "zip")
        )
        if task.stage == "package":
            _require(
                build.source_preview_id == task.candidate_build_id
                and str(build.source_test_run_id) == task.resume_data.get("test_report_id")
            )
        task.candidate_build_id = build.id
    elif task.stage in {"test", "verify"}:
        scope = "package" if task.stage == "verify" else task.phase
        _require(
            db.scalar(
                text(
                    "SELECT id FROM passed_tests WHERE run_id=:run AND build_id=:build AND id=:report AND scope=:scope"
                ),
                {
                    "run": run.id,
                    "build": task.candidate_build_id,
                    "report": _id(result, "report_id"),
                    "scope": scope,
                },
            )
        )


def stage_result(sessions, claim: Claim, result: StepResult) -> bool:
    """Persist the payload outside the graph. The graph only carries IDs and branch labels."""
    with sessions.begin() as db:
        task = authorized(db, claim)
        run = db.get(Run, claim.run_id)
        run.result = result.model_dump(mode="json")
        batch = db.get(Batch, task.batch_id)
        return (
            batch.mode == "staged"
            and task.stage in batch.gates
            and result.outcome in {"ready", "pass", "adjust", "polish"}
        )


def finish_step(sessions, claim: Claim, state: dict, checkpoint: str):
    with sessions.begin() as db:
        task = authorized(db, claim)
        run = db.get(Run, claim.run_id)
        run.checkpoint_id = checkpoint
        saved = task.resume_data
        resuming = bool(saved.get("approved"))
        if resuming:
            _require(
                state.get("approved") == saved["approved"] and state["gate_id"] == saved["gate_id"]
            )
            original = db.get(Run, UUID(saved["gate_thread"]))
            _require(
                original
                and original.status == "interrupted"
                and original.task_id == task.id
                and original.req_no == claim.req_no
                and original.step_no == claim.step_no
            )
            result = StepResult.model_validate(original.result)
            run.result = {
                "approval": saved["approved"],
                "origin": str(original.id),
                "summary": "确认已生效",
            }
        else:
            result = StepResult.model_validate(run.result)
            _check(db, task, run, result)
        next_stage = destination(claim.stage, claim.phase, result.outcome)
        _require(next_stage == state["target"])
        if state.get("gate_id") and not resuming:
            task.status = "waiting_approval"
            task.reason = (
                "等待确认"
                + {"plan": "策划方案", "test": "试玩结果", "judge": "原型决策"}[task.stage]
            )
            task.resume_data = {
                **saved,
                "gate_thread": claim.thread_id,
                "gate_id": state["gate_id"],
                "gate_checkpoint": checkpoint,
                "gate_step": claim.step_no,
                "next_stage": next_stage,
            }
            _end_run(db, task, "interrupted")
            _event(
                db,
                task,
                "approval.required",
                run_id=claim.run_id,
                gate_id=state["gate_id"],
                summary=result.summary,
                next_stage=next_stage,
            )
            return
        if claim.stage == "develop" and result.outcome == "ready":
            if not publish_preview(db, claim, task.candidate_build_id):
                raise AppError(409, "preview_rejected", "当前候选预览不满足开放条件")
            return
        if next_stage == "delivered":
            if not accept_release(db, claim, task.candidate_build_id, _id(result, "report_id")):
                raise AppError(409, "release_rejected", "未通过正式包入库核验")
            return
        task.reason = None
        task.resume_data = {
            k: v
            for k, v in saved.items()
            if k
            in {
                "base_build_id",
                "repair",
                "failed_report_id",
                "asset_run_id",
                "repair_history",
                "test_report_id",
                "rollback",
            }
        }
        if next_stage == "needs_review":
            task.status = "needs_review"
            task.reason = result.summary
            task.resume_data = {**task.resume_data, "new_attempt": True}
        elif next_stage in {"shelved", "skipped"}:
            task.status = next_stage
            task.reason = result.summary
        elif (
            claim.stage == "evaluate"
            and db.get(Batch, task.batch_id).selection_limit is not None
            and not task.admitted_at
        ):
            task.status = "waiting_selection"
        else:
            if claim.stage == "evaluate":
                task.admitted_at = func.clock_timestamp()
            if claim.stage == "test" and result.outcome == "pass":
                task.resume_data = {
                    **{
                        k: v
                        for k, v in task.resume_data.items()
                        if k in {"asset_run_id", "base_build_id"}
                    },
                    "test_report_id": str(_id(result, "report_id")),
                }
            if claim.stage == "judge":
                if result.outcome == "polish":
                    task.phase = "polish"
                if task.candidate_build_id:
                    task.resume_data = {
                        "base_build_id": str(task.candidate_build_id),
                        "feedback": [result.summary, result.data["evidence"].get("next_action")],
                    }
                task.candidate_build_id = None
                task.plan_id = None
            if claim.stage == "assets":
                task.resume_data = {**task.resume_data, "asset_run_id": str(run.id)}
            if result.outcome.startswith("repair_"):
                base = result.data.get("base_build_id") or task.candidate_build_id
                if next_stage == "package":
                    base = None
                history = list(saved.get("repair_history", []))
                evidence = result.data.get("failure_key")
                if evidence and evidence in history:
                    task.reason = "同一问题复测后无新进展，请复核证据"
                    task.status = "needs_review"
                    task.resume_data = {
                        **task.resume_data,
                        "new_attempt": True,
                        "repair": result.issues,
                    }
                    _end_run(db, task, "completed")
                    _event(
                        db,
                        task,
                        "repair.stalled",
                        run_id=run.id,
                        reason=task.reason,
                        evidence=result.evidence,
                    )
                    return
                task.resume_data = {
                    **task.resume_data,
                    "repair": result.issues,
                    "failed_report_id": result.data.get("report_id"),
                    "repair_history": history + ([evidence] if evidence else []),
                    "repair_commit": result.data.get("repair_commit"),
                }
                if base:
                    task.resume_data = {**task.resume_data, "base_build_id": str(base)}
                if next_stage == "package":
                    source = db.get(Build, task.candidate_build_id)
                    if source and source.kind == "zip":
                        task.candidate_build_id = source.source_preview_id
            task.stage = next_stage
            task.status = "queued"
            task.ready_at = func.clock_timestamp()
            task.step_no += 1
        _end_run(db, task, "completed")
        _event(
            db,
            task,
            "step.completed",
            run_id=claim.run_id,
            previous_stage=claim.stage,
            completed_step=claim.step_no,
            status=task.status,
            summary=result.summary,
            outcome=result.outcome,
            evidence=result.evidence,
        )


def record_discard(sessions, claim: Claim):
    """Leave a trace of an ignored late completion without touching any game pointer."""
    from app.db.models import Event

    with sessions.begin() as db:
        task = db.get(Task, claim.task_id, with_for_update=True)
        run = db.get(Run, claim.run_id)
        if (
            not task
            or not run
            or run.task_id != task.id
            or run.status not in {"obsolete", "expired"}
        ):
            return False
        if db.scalar(
            select(Event.seq).where(
                Event.task_id == task.id, Event.run_id == run.id, Event.kind == "step.discarded"
            )
        ):
            return False
        _event(
            db,
            task,
            "step.discarded",
            run_id=run.id,
            previous_req_no=run.req_no,
            previous_step_no=run.step_no,
            previous_stage=run.stage,
            summary=f"需求 {run.req_no} 的旧执行已失效，结果未用于更新当前版本",
        )
        return True


def fail_step(sessions, claim: Claim, error: AppError, *, retry: bool = False):
    with sessions.begin() as db:
        try:
            task = authorized(db, claim)
        except Obsolete:
            return
        count = task.resume_data.get("retry_count", 0)
        unresolved = _needs_reconciliation(db, task.id)
        requeue = retry and not unresolved and count < 3 and not task.resume_data.get("gate_thread")
        run = db.get(Run, claim.run_id)
        run.result = {"error": error.code, "summary": error.message}
        task.status = "queued" if requeue else "needs_review"
        task.reason = error.message
        task.resume_data = {
            **task.resume_data,
            "retry_count": count + 1,
            "new_attempt": not requeue
            and not unresolved
            and error.code not in {"budget", "pricing_missing"},
            "error_code": error.code,
            "receipt_wait": claim.step_no if unresolved else None,
        }
        if claim.stage == "assets" and error.details and error.details.get("invalid_action"):
            task.resume_data = {
                **task.resume_data,
                "invalid_action": error.details["invalid_action"],
            }
        if requeue:
            task.ready_at = func.clock_timestamp() + timedelta(seconds=2 ** (count + 1))
        _end_run(db, task, "error")
        _event(
            db,
            task,
            "step.error",
            run_id=claim.run_id,
            status=task.status,
            code=error.code,
            reason=error.message,
            unresolved=unresolved,
        )
