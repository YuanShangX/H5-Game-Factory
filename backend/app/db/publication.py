"""Advance one authorized run, its game pointers and its event in the same statement."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import Select, Text, cast, select, text
from sqlalchemy.orm import Session

from .models import Build, Event, Release, Requirement
from .tasks import Claim


def published_builds() -> Select[tuple[Build]]:
    """Only a committed publication makes a bootable artifact available for reuse."""
    opened = (
        select(Event.seq)
        .where(
            Event.task_id == Build.task_id,
            Event.run_id == Build.run_id,
            Event.kind == "preview.ready",
            Event.payload["build_id"].astext == cast(Build.id, Text),
        )
        .exists()
    )
    accepted = select(Release.build_id).where(Release.build_id == Build.id).exists()
    return select(Build).where(
        Build.boot_ok,
        ((Build.kind == "preview") & opened) | ((Build.kind == "zip") & accepted),
    )


def default_build_id(req: Requirement, builds: Sequence[Build]) -> UUID | None:
    """Follow this requirement's published builds, starting from its chosen baseline."""
    latest = max(
        (b for b in builds if b.task_id == req.task_id and b.req_no == req.req_no),
        key=lambda b: b.version_no,
        default=None,
    )
    if latest:
        return latest.id
    if req.base_build_id and any(b.id == req.base_build_id for b in builds):
        return req.base_build_id
    return None


_PREVIEW = text("""
WITH moved AS (
  UPDATE tasks t SET status = 'queued', stage = 'test', step_no = step_no + 1,
    active_run_id = NULL, lease_until = NULL, ready_at = clock_timestamp(),
    event_seq = event_seq + 1, reason = NULL,
    resume_data = t.resume_data - ARRAY['repair_commit','retry_count','new_attempt','repair','rollback','test_report_id','local_patch']::text[]
  FROM builds b
  WHERE t.id = :task_id AND t.status = 'running' AND t.stage = 'develop'
    AND t.active_run_id = :run_id AND t.req_no = :req_no AND t.step_no = :step_no AND t.lease_until > clock_timestamp()
    AND t.candidate_build_id = :build_id AND b.id = t.candidate_build_id
    AND EXISTS (
      SELECT 1 FROM runs r WHERE r.id = :run_id AND r.status = 'running'
        AND r.stage = t.stage AND r.phase = t.phase
    )
    AND b.run_id = :run_id AND b.kind = 'preview' AND b.boot_ok
  RETURNING t.*
), finished AS (
  UPDATE runs r SET status = 'completed', finished_at = clock_timestamp()
  FROM moved m WHERE r.id = :run_id AND r.task_id = m.id RETURNING r.id, r.task_id
), visible AS (
  UPDATE games g SET playable_build_id = m.candidate_build_id
  FROM moved m WHERE g.id = m.game_id RETURNING g.id
)
INSERT INTO events (task_id, seq, run_id, kind, payload)
SELECT m.id, m.event_seq, f.id, 'preview.ready',
       jsonb_build_object('build_id', m.candidate_build_id, 'req_no', m.req_no,
                          'step_no', m.step_no - 1, 'next_stage', m.stage)
FROM moved m JOIN finished f ON f.task_id = m.id JOIN visible v ON v.id = m.game_id
RETURNING task_id, seq, payload
""")

_ACCEPT = text("""
WITH eligible AS (
  SELECT t.id, t.game_id, b.id AS build_id, tr.id AS test_run_id
  FROM tasks t JOIN builds b ON b.id = t.candidate_build_id
  JOIN builds src ON src.id = b.source_preview_id AND src.kind = 'preview'
    AND src.boot_ok AND src.git_commit = b.git_commit
  JOIN passed_tests prior ON prior.build_id = src.id AND prior.scope = 'polish'
    AND prior.id = b.source_test_run_id
  JOIN passed_tests tr ON tr.build_id = b.id AND tr.run_id = t.active_run_id
  WHERE t.id = :task_id AND t.status = 'running' AND t.stage = 'verify'
    AND t.phase = 'polish' AND t.active_run_id = :run_id AND t.req_no = :req_no AND t.step_no = :step_no
    AND t.lease_until > clock_timestamp() AND b.id = :build_id AND tr.id = :test_run_id
    AND b.kind = 'zip' AND tr.scope = 'package'
    AND EXISTS (SELECT 1 FROM runs r WHERE r.id = :run_id AND r.status = 'running')
    AND NOT EXISTS (
      SELECT 1 FROM build_assets ba JOIN assets a ON a.id = ba.asset_id
      WHERE ba.build_id = b.id AND (NOT a.permitted OR btrim(a.usage_terms) = '')
    )
    AND NOT EXISTS (
      SELECT 1 FROM build_assets ba WHERE ba.build_id IN (b.id, src.id)
      GROUP BY ba.package_path, ba.asset_id HAVING count(*) <> 2
    )
  FOR UPDATE OF t
), moved AS (
  UPDATE tasks t SET status = 'delivered', active_run_id = NULL, lease_until = NULL,
    event_seq = event_seq + 1, reason = NULL, resume_data = '{}'
  FROM eligible e WHERE t.id = e.id AND t.status = 'running'
    AND t.active_run_id = :run_id AND t.req_no = :req_no AND t.step_no = :step_no AND t.candidate_build_id = :build_id
    AND t.lease_until > clock_timestamp()
  RETURNING t.*, e.test_run_id
), finished AS (
  UPDATE runs r SET status = 'completed', finished_at = clock_timestamp()
  FROM moved m WHERE r.id = :run_id AND r.task_id = m.id RETURNING r.id, r.task_id
), accepted AS (
  INSERT INTO releases (build_id, game_id, test_run_id)
  SELECT candidate_build_id, game_id, test_run_id FROM moved
  RETURNING game_id, build_id
), visible AS (
  UPDATE games g SET playable_build_id = a.build_id, accepted_build_id = a.build_id
  FROM accepted a WHERE g.id = a.game_id RETURNING g.id
)
INSERT INTO events (task_id, seq, run_id, kind, payload)
SELECT m.id, m.event_seq, f.id, 'release.accepted',
       jsonb_build_object('build_id', m.candidate_build_id, 'test_run_id', m.test_run_id,
                          'req_no', m.req_no, 'step_no', m.step_no)
FROM moved m JOIN finished f ON f.task_id = m.id JOIN visible v ON v.id = m.game_id
RETURNING task_id, seq, payload
""")


def _parameters(claim: Claim, build_id: UUID) -> dict:
    return {
        "task_id": claim.task_id,
        "run_id": claim.run_id,
        "req_no": claim.req_no,
        "step_no": claim.step_no,
        "build_id": build_id,
    }


def publish_preview(session: Session, claim: Claim, build_id: UUID) -> bool:
    """Only a bootable candidate from this exact development run can become playable."""
    session.flush()
    updated = session.execute(_PREVIEW, _parameters(claim, build_id)).one_or_none()
    if updated:
        session.expire_all()
    return updated is not None


def accept_release(session: Session, claim: Claim, build_id: UUID, test_run_id: UUID) -> bool:
    """Record a verified ZIP. A retry of the same accepted report is idempotent."""
    session.flush()
    params = {**_parameters(claim, build_id), "test_run_id": test_run_id}
    updated = session.execute(_ACCEPT, params).one_or_none()
    if updated:
        session.expire_all()
        return True
    accepted = (
        select(Release.build_id)
        .join(Build, Build.id == Release.build_id)
        .where(
            Release.build_id == build_id,
            Release.test_run_id == test_run_id,
            Build.task_id == claim.task_id,
            Build.req_no == claim.req_no,
        )
    )
    return session.scalar(accepted) is not None
