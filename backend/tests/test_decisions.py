"""The live request is opt-in. Error and branch coverage uses isolated fixtures."""

import asyncio
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.ai.gateway import Reply
from app.config import Settings, get_settings
from app.db.connection import BACKEND
from app.db.ideas import import_file
from app.db.models import Decision, IdeaSource, Operation, Task
from app.db.models import TestResult as Result
from app.db.tasks import start_idea_batch
from app.errors import AppError
from app.harness.context import Harness
from app.harness.files import fingerprint, manifest, sha
from app.production import handlers
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_live_model import solid
from tests.test_publication import _advance, _develop, _report


def source_id(db, no=1):
    import_file(db, BACKEND.parents[1] / "source/ideas/创意玩法清单.csv")
    return db.scalar(select(IdeaSource.idea_id).where(IdeaSource.source_no == str(no)))


@pytest.mark.skipif(os.getenv("H5_LIVE_MODEL") != "1", reason="opt-in provider call")
def test_real_selection(sessions, engine):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), [source_id(db)])
    with checkpoints(engine, schema=None) as saver:
        w = Worker(Workflow(Harness(sessions, get_settings(), handlers()), saver))
        assert asyncio.run(w.once())
    with sessions() as db:
        task = db.get(Task, key)
        decision = db.scalar(select(Decision))
        assert decision and decision.outcome in {"recommend", "skip"}, task.reason
        assert decision.rationale and decision.evidence["controls"]
        assert db.scalar(select(Operation.actual_cost)) > 0
        print(decision.outcome, decision.evidence["quality"], decision.rationale)


class FixtureGateway:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def model_for(self, vision):
        return "fixture"

    async def complete(self, messages, **kwargs):
        self.calls.append(messages)
        if self.outcome == "timeout":
            raise AppError(504, "model_timeout", "结果未知")
        data = dict(
            outcome=self.outcome,
            rationale="选题理由",
            quality=80,
            fun="挑战",
            controls="操作",
            feasibility="单机",
            risks=[],
        )
        if self.outcome in {"polish", "adjust", "shelve"}:
            data.update(observations=["一次操作"], next_action="调整反馈")
        return Reply(
            text=json.dumps(data),
            calls=[],
            model="fixture",
            provider_id=None,
            input_tokens=1,
            output_tokens=1,
        )


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("skip", "skipped"),
        ("recommend", "queued"),
        ("bad", "needs_review"),
        ("timeout", "needs_review"),
    ],
)
def test_selection(sessions, engine, ideas, outcome, expected, tmp_path):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
    gateway = FixtureGateway(outcome)
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(
                Harness(
                    sessions,
                    Settings(_env_file=None, data_root=tmp_path),
                    {"evaluate": handlers()["evaluate"]},
                    gateway=gateway,
                ),
                saver,
            )
        )
        assert asyncio.run(worker.once())
        assert not asyncio.run(worker.once())
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == expected, task.reason
        assert (db.scalar(select(Decision)) is None) == (expected == "needs_review")
        assert len(gateway.calls) == 1
        if outcome == "timeout":
            assert db.scalar(select(Operation.status)) == "unknown"


@pytest.mark.parametrize("outcome", ["polish", "adjust", "shelve", "missing", "changed"])
def test_judge_links_prototype_and_observations(sessions, engine, ideas, tmp_path, outcome):
    with sessions.begin() as db:
        task, _, build = _develop(db, ideas)
        key = task.id
        task.phase = "prototype"
        preview = tmp_path / build.path
        preview.mkdir(parents=True)
        (preview / "index.html").write_text("test")
        build.digest = fingerprint(manifest(preview))
        test = _advance(db, task, "test")
        report = _report(db, task, test, build, "prototype", sealed=False)
        frame = tmp_path / "games" / str(task.game_id) / "evidence" / str(report.id) / "play.png"
        frame.parent.mkdir(parents=True)
        frame.write_bytes(solid(0))
        results = list(db.scalars(select(Result).where(Result.test_run_id == report.id)))
        for row in results:
            data = json.dumps(
                {
                    "build_id": str(build.id),
                    "digest": build.digest,
                    "case": row.case_key,
                    "outcome": row.outcome,
                    "actual": row.actual,
                }
            ).encode()
            (frame.parent / (row.case_key + ".json")).write_bytes(data)
            row.actual = {**row.actual, "evidence_digest": sha(data), "action_count": 0}
        db.flush()
        body = json.dumps(
            {
                "id": str(report.id),
                "run_id": str(report.run_id),
                "scope": report.scope,
                "blockers": report.blockers,
                "environment": {
                    "frames": [{"file": "play.png", "digest": sha(frame.read_bytes())}]
                },
                "build_id": str(build.id),
                "digest": build.digest,
                "cases": {row.case_key: row.actual["evidence_digest"] for row in results},
            }
        ).encode()
        (frame.parent / "report.json").write_bytes(body)
        report.environment = {
            "report_digest": sha(body),
            "frames": [{"file": "play.png", "digest": sha(frame.read_bytes())}],
        }
        report.sealed_at = datetime.now(UTC)
        db.flush()
        if outcome == "missing":
            frame.unlink()
        if outcome == "changed":
            (preview / "index.html").write_text("different")
        task.resume_data = {"test_report_id": str(report.id)}
        claim = _advance(db, task, "judge")
    gateway = FixtureGateway(outcome)
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(
                Harness(
                    sessions,
                    Settings(_env_file=None, data_root=tmp_path),
                    handlers(),
                    gateway=gateway,
                ),
                saver,
            )
        )
        asyncio.run(worker.process(claim))
    with sessions() as db:
        task = db.get(Task, key)
        if outcome in {"missing", "changed"}:
            assert not gateway.calls and task.status == "needs_review"
            assert not db.scalar(select(Decision))
        else:
            assert task.status == ("shelved" if outcome == "shelve" else "queued"), task.reason
            assert (task.phase == "polish") == (outcome == "polish")
            assert db.scalar(select(Decision)).evidence["report_id"] == str(report.id)
            assert gateway.calls[0][1].content[1]["type"] == "image_url"
