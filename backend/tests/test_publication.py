"""Exercise persistence invariants with synthetic build and report records, no real games."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.db.models import (
    Asset,
    Build,
    BuildAsset,
    Event,
    Game,
    Plan,
    Release,
    Requirement,
    Run,
    Task,
)
from app.db.models import TestCase as Case
from app.db.models import TestResult as Result
from app.db.models import TestRun as Report
from app.db.publication import accept_release, publish_preview
from app.db.tasks import claim_step, set_paused, start_idea_batch
from app.main import create_app
from tests.test_workflow import command

BASE_CASES = ("load", "play", "finish", "restart")


def _advance(session, task, stage):
    """Stand in for the future workflow's plan, test and package transitions."""
    current = session.get(Run, task.active_run_id)
    current.status = "completed"
    current.finished_at = datetime.now(UTC)
    task.status = "queued"
    task.stage = stage
    task.active_run_id = task.lease_until = None
    task.step_no += 1
    session.flush()
    return claim_step(session, "worker")


def _build(session, task, claim, *, source=None, prior=None, commit="git-A"):
    build = Build(
        game_id=task.game_id,
        task_id=task.id,
        req_no=task.req_no,
        run_id=claim.run_id,
        plan_id=task.plan_id,
        version_no=task.step_no,
        kind="zip" if source else "preview",
        source_preview_id=source,
        source_test_run_id=prior,
        git_commit=commit,
        path=f"games/{task.game_id}/{task.step_no}",
        digest=("a" if source else "b") * 64,
        boot_ok=True,
    )
    session.add(build)
    session.flush()
    task.candidate_build_id = build.id
    session.flush()
    return build


def _develop(session, ideas, *, base_cases=BASE_CASES):
    (key,) = start_idea_batch(session, uuid4(), ideas[:1])
    task = session.get(Task, key)
    task.stage = "plan"
    task.phase = "polish"
    claim = claim_step(session, "worker")
    plan = Plan(task_id=key, req_no=1, run_id=claim.run_id, body={"schema_version": 1})
    session.add(plan)
    session.flush()
    for case_key in base_cases:
        session.add(Case(plan_id=plan.id, case_key=case_key, scope="all", scenario={"initial": {}}))
    for scope in ("prototype", "polish", "package"):
        session.add(Case(plan_id=plan.id, case_key=scope, scope=scope, scenario={}))
    session.flush()
    plan.frozen_at = datetime.now(UTC)
    task.plan_id = plan.id
    claim = _advance(session, task, "develop")
    return task, claim, _build(session, task, claim)


def _report(
    session,
    task,
    claim,
    build,
    scope,
    *,
    outcome="pass",
    blockers=None,
    omit=None,
    observed=None,
    sealed=True,
):
    report = Report(
        task_id=task.id,
        req_no=task.req_no,
        plan_id=task.plan_id,
        run_id=claim.run_id,
        build_id=build.id,
        observed_digest=observed or build.digest,
        scope=scope,
        environment={"offline": True},
        blockers=blockers or [],
        report_path=f"reports/{claim.run_id}",
    )
    session.add(report)
    session.flush()
    for key in (*BASE_CASES, scope):
        if key == omit:
            continue
        session.add(
            Result(
                test_run_id=report.id,
                plan_id=task.plan_id,
                case_key=key,
                outcome=outcome if key == scope else "pass",
                actual={"seen": True},
                evidence_path=f"logs/{key}",
            )
        )
    session.flush()
    if sealed:
        report.sealed_at = datetime.now(UTC)
        session.flush()
    return report


def _verify(session, ideas, *, commit="git-A", prior_outcome="pass"):
    task, dev, preview = _develop(session, ideas)
    assert publish_preview(session, dev, preview.id)
    assert task.stage == "test" and task.status == "queued"
    test = claim_step(session, "tester")
    prior = _report(session, task, test, preview, "polish", outcome=prior_outcome)
    package = _advance(session, task, "package")
    candidate = _build(session, task, package, source=preview.id, prior=prior.id, commit=commit)
    verify = _advance(session, task, "verify")
    return task, verify, candidate, prior


def _passed(session, report):
    return bool(session.scalar(text("SELECT 1 FROM passed_tests WHERE id=:id"), {"id": report.id}))


def test_registered_preview_is_not_visible_before_publication(engine, sessions, ideas, tmp_path):
    with sessions.begin() as db:
        task, claim, preview = _develop(db, ideas)
        key, build = task.id, preview.id
    with TestClient(
        create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    ) as api:
        base = f"/api/tasks/{key}"
        assert not api.get(base).json()["builds"]
        assert api.get(f"{base}/builds/{build}/preview").status_code == 404
        assert api.get(f"{base}/builds/{build}/details").status_code == 404
        result = command(sessions, key, "rollback", viewed_build_id=build)
        assert result["status"] == "rejected"
        with sessions.begin() as db:
            assert publish_preview(db, claim, build)
        assert api.get(base).json()["default_build_id"] == str(build)


def test_change_without_explicit_view_keeps_prior_selected_baseline(sessions, ideas):
    with sessions.begin() as db:
        task, claim, first = _develop(db, ideas)
        assert publish_preview(db, claim, first.id)
        claim_step(db, "tester")
        second_claim = _advance(db, task, "develop")
        second = _build(db, task, second_claim)
        assert publish_preview(db, second_claim, second.id)
        key, game, v1, v2 = task.id, task.game_id, first.id, second.id
    assert (
        command(sessions, key, "change", text="调整特效", viewed_build_id=v1)["status"] == "applied"
    )
    assert command(sessions, key, "change", req_no=2, text="保持原来颜色")["status"] == "applied"
    with sessions() as db:
        assert db.get(Requirement, (key, 3)).base_build_id == v1
        assert db.get(Game, game).playable_build_id == v2


def test_old_run_cannot_replace_new_preview(sessions, ideas):
    with sessions.begin() as session:
        task, old, preview = _develop(session, ideas)
        key = task.id
        game_id = task.game_id
        preview.boot_ok = False
        assert not publish_preview(session, old, preview.id)
        preview.boot_ok = True
        assert not publish_preview(session, replace(old, req_no=2), preview.id)
        assert not publish_preview(session, replace(old, step_no=1), preview.id)
        set_paused(session, key, uuid4(), 1, paused=True)
        set_paused(session, key, uuid4(), 1, paused=False)
        newer = claim_step(session, "W2")
        assert not publish_preview(session, newer, preview.id)
        assert not publish_preview(session, old, preview.id)
        assert session.get(Game, game_id).playable_build_id is None
        # A retry uses the same step number, but the candidate has a new game version.
        newer_build = Build(
            game_id=game_id,
            task_id=key,
            req_no=1,
            run_id=newer.run_id,
            plan_id=task.plan_id,
            version_no=preview.version_no + 1,
            kind="preview",
            git_commit="new",
            path="new-preview",
            digest="a" * 64,
            boot_ok=True,
        )
        session.add(newer_build)
        session.flush()
        task.candidate_build_id = newer_build.id
        assert publish_preview(session, newer, newer_build.id)
        assert not publish_preview(session, old, preview.id)
        assert session.get(Game, game_id).playable_build_id == newer_build.id
        assert session.get(Game, game_id).accepted_build_id is None


def test_accept_and_retry_current_zip_only(sessions, ideas):
    with sessions.begin() as session:
        task, claim, candidate, prior = _verify(session, ideas)
        report = _report(session, task, claim, candidate, "package")
        assert _passed(session, prior) and _passed(session, report)
        game = session.get(Game, task.game_id)
        assert game.playable_build_id == candidate.source_preview_id
        assert game.accepted_build_id is None
        assert not accept_release(session, claim, candidate.id, prior.id)
        assert not accept_release(session, replace(claim, run_id=uuid4()), candidate.id, report.id)
        assert not accept_release(session, claim, candidate.source_preview_id, report.id)
        assert accept_release(session, claim, candidate.id, report.id)
        assert task.status == "delivered" and task.active_run_id is None
        assert game.accepted_build_id == game.playable_build_id == candidate.id
        assert session.get(Run, claim.run_id).status == "completed"
        assert session.get(Event, (task.id, task.event_seq)).kind == "release.accepted"
        assert session.get(Release, candidate.id).test_run_id == report.id
        ids = candidate.id, report.id
    with sessions.begin() as session:
        assert accept_release(session, claim, *ids)
        assert session.scalar(select(func.count()).select_from(Release)) == 1
        assert (
            session.scalar(
                select(func.count()).select_from(Event).where(Event.kind == "release.accepted")
            )
            == 1
        )


@pytest.mark.parametrize(
    "report_kwargs",
    [
        {"omit": "restart"},
        {"omit": "package"},
        {"outcome": "fail"},
        {"outcome": "unknown"},
        {"blockers": ["play blocked"]},
        {"sealed": False},
    ],
)
def test_incomplete_or_failed_report_never_released(sessions, ideas, report_kwargs):
    with sessions.begin() as session:
        task, claim, build, _ = _verify(session, ideas)
        report = _report(session, task, claim, build, "package", **report_kwargs)
        assert not _passed(session, report)
        assert not accept_release(session, claim, build.id, report.id)
        assert (
            task.status == "running" and session.get(Game, task.game_id).accepted_build_id is None
        )
        with pytest.raises(IntegrityError, match="verified ZIP"), session.begin_nested():
            session.add(Release(build_id=build.id, game_id=task.game_id, test_run_id=report.id))
            session.flush()


@pytest.mark.parametrize("why", ["commit", "prior", "assets", "expired", "missing_reference"])
def test_release_checks_evidence_and_lease(sessions, ideas, why):
    with sessions.begin() as session:
        task, claim, build, prior = _verify(
            session,
            ideas,
            commit="git-B" if why == "commit" else "git-A",
            prior_outcome="fail" if why == "prior" else "pass",
        )
        report = _report(session, task, claim, build, "package")
        if why in {"assets", "missing_reference"}:
            asset = Asset(
                path="assets/unlicensed",
                digest="d" * 64,
                source="external",
                usage_terms="pending",
                permitted=why == "missing_reference",
            )
            session.add(asset)
            session.flush()
            session.add(
                BuildAsset(
                    build_id=build.source_preview_id if why == "missing_reference" else build.id,
                    asset_id=asset.id,
                    package_path="assets/cat.png",
                )
            )
        elif why == "expired":
            task.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        assert _passed(session, report)
        assert not accept_release(session, claim, build.id, report.id)
        assert session.get(Game, task.game_id).playable_build_id == prior.build_id
        assert session.scalar(select(func.count()).select_from(Release)) == 0


def test_digest_fk_and_immutable_evidence(sessions, ideas):
    with sessions.begin() as session:
        task, claim, build, prior = _verify(session, ideas)
        with pytest.raises(IntegrityError), session.begin_nested():
            _report(session, task, claim, build, "package", observed="f" * 64)
        report = _report(session, task, claim, build, "package", omit="finish")
        assert not _passed(session, report)
        with pytest.raises(IntegrityError, match="verified ZIP"), session.begin_nested():
            session.add(
                Release(build_id=prior.build_id, game_id=task.game_id, test_run_id=prior.id)
            )
            session.flush()
        with pytest.raises(IntegrityError, match="snapshot is closed"), session.begin_nested():
            session.add(
                Result(
                    test_run_id=report.id,
                    plan_id=task.plan_id,
                    case_key="finish",
                    outcome="pass",
                    actual={},
                    evidence_path="late",
                )
            )
            session.flush()
        for sql in (
            "UPDATE plans SET body='{}'",
            "DELETE FROM test_cases WHERE case_key='finish'",
            "UPDATE test_cases SET required=false",
            "UPDATE test_runs SET sealed_at=NULL",
            "UPDATE test_results SET outcome='fail'",
            "DELETE FROM test_results",
        ):
            with pytest.raises(IntegrityError, match="snapshot is closed"), session.begin_nested():
                session.execute(text(sql))
        assert not _passed(session, report)
        assert _passed(session, prior)


def test_no_report_can_skip_the_four_base_cases(sessions, ideas):
    with sessions.begin() as session:
        task, dev, preview = _develop(session, ideas, base_cases=("load", "play", "finish"))
        assert publish_preview(session, dev, preview.id)
        test = claim_step(session, "tester")
        report = _report(session, task, test, preview, "polish", omit="restart")
        assert not _passed(session, report)
