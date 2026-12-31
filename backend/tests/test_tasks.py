from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db.models import Batch, Command, Event, Game, Operation, Requirement, Run, Task
from app.db.tasks import claim_step, recover_expired, renew_lease, set_paused, start_idea_batch


def test_batch_request_id_and_first_requirement(sessions, ideas):
    batch_id = uuid4()
    settings = dict(
        mode="staged",
        gates=["plan", "judge"],
        selection_limit=1,
        budget=Decimal("10.50"),
        currency="CNY",
    )
    with sessions.begin() as session:
        tasks = start_idea_batch(session, batch_id, ideas, **settings)
    with sessions.begin() as session:
        assert tasks == start_idea_batch(session, batch_id, ideas, **settings)
        assert len(tasks) == 2
        assert session.get(Batch, batch_id).gates == ["plan", "judge"]
        with pytest.raises(ValueError, match="其他请求"):
            start_idea_batch(session, batch_id, ideas[:1], **settings)
        assert session.scalar(select(func.count()).select_from(Game)) == 2
        assert session.scalar(select(func.count()).select_from(Requirement)) == 2
        for key in tasks:
            task = session.get(Task, key)
            assert task.status == "queued" and task.req_no == task.step_no == task.event_seq == 1
            assert session.get(Requirement, (key, 1)).game_id == task.game_id
            assert session.get(Event, (key, 1)).kind == "task.created"


def test_skip_locked_and_pause_replay(sessions, ideas):
    with sessions.begin() as session:
        keys = start_idea_batch(session, uuid4(), ideas)
    with sessions.begin() as first:
        claim = claim_step(first, "W1")
        with sessions.begin() as second:
            other = claim_step(second, "W2")
            assert claim_step(second, "W3") is None
    assert {claim.task_id, other.task_id} == set(keys)
    key, cmd = claim.task_id, uuid4()
    with sessions.begin() as session:
        assert renew_lease(session, claim)
        receipt = set_paused(session, key, cmd, 1, paused=True)
        assert receipt["task_status"] == "paused"
        assert session.get(Run, claim.run_id).status == "obsolete"
        assert not renew_lease(session, claim)
        assert renew_lease(session, other)
    with sessions.begin() as session:
        resume = set_paused(session, key, uuid4(), 1, paused=False)
        assert resume["task_status"] == "queued"
        retry = claim_step(session, "W3")
        assert retry.run_id != claim.run_id and retry.step_no == claim.step_no
        assert not renew_lease(session, claim)
        assert set_paused(session, key, cmd, 1, paused=True) == receipt
        with pytest.raises(ValueError, match="指令编号"):
            set_paused(session, key, cmd, 1, paused=False)
        assert set_paused(session, key, uuid4(), 2, paused=True)["status"] == "rejected"
        assert session.get(Task, key).status == "running"
        assert session.scalar(select(func.count()).select_from(Command)) == 3
        events = list(
            session.scalars(select(Event).where(Event.task_id == key).order_by(Event.seq))
        )
        assert [event.seq for event in events] == list(range(1, 7))
        assert events[-1].kind == "command.rejected"


def test_pause_preserves_approval_and_review(sessions, ideas):
    with sessions.begin() as session:
        keys = start_idea_batch(session, uuid4(), ideas)
        for key, status in zip(keys, ["waiting_approval", "needs_review"], strict=True):
            task = session.get(Task, key)
            task.status = status
            task.reason = "原始原因"
            task.resume_data = {"gate_thread": "saved", "gate_id": "approval"}
            set_paused(session, key, uuid4(), 1, paused=True)
            set_paused(session, key, uuid4(), 1, paused=False)
            assert task.status == status and task.reason == "原始原因"
            assert task.resume_data == {"gate_thread": "saved", "gate_id": "approval"}
        assert claim_step(session, "W") is None


def test_expired_lease_with_unsettled_charge(sessions, ideas):
    with sessions.begin() as session:
        start_idea_batch(session, uuid4(), ideas)
        first = claim_step(session, "W1")
        second = claim_step(session, "W2")
        session.add(
            Operation(
                task_id=first.task_id,
                req_no=1,
                step_no=1,
                first_run_id=first.run_id,
                op_key="assets:cat",
                input_hash="3" * 64,
                provider="image",
                external_id="request-1",
                status="unknown",
                reserved_cost=Decimal("2.00"),
            )
        )
        for claim in (first, second):
            session.get(Task, claim.task_id).lease_until = datetime.now(UTC) - timedelta(seconds=10)
        assert not renew_lease(session, first)
    with sessions.begin() as session:
        assert {recover_expired(session), recover_expired(session)} == {
            first.task_id,
            second.task_id,
        }
        assert recover_expired(session) is None
        assert session.get(Task, first.task_id).status == "needs_review"
        assert session.get(Run, first.run_id).status == "expired"
        assert session.scalar(select(Operation.reserved_cost)) == Decimal("2")
        new = claim_step(session, "W3")
        assert new.task_id == second.task_id and new.step_no == 1 and new.run_id != second.run_id
        assert not renew_lease(session, second)
        assert claim_step(session, "W1") is None


def test_active_task_uniqueness_and_deferred_requirement(sessions, ideas):
    with sessions.begin() as session:
        (key,) = start_idea_batch(session, uuid4(), ideas[:1])
        game_id = session.get(Task, key).game_id
        set_paused(session, key, uuid4(), 1, paused=True)
    with pytest.raises(IntegrityError, match="one_open_task_per_game"), sessions.begin() as session:
        batch = Batch(id=uuid4(), request_hash="3" * 64)
        session.add(batch)
        session.flush()
        session.add(Task(game_id=game_id, batch_id=batch.id))
        session.flush()
    with pytest.raises(IntegrityError, match="fk_task_requirement"), sessions.begin() as session:
        task = session.get(Task, key)
        task.req_no = 2
        session.flush()  # first half succeeds, commit fails without the matching requirement
    with sessions.begin() as session:
        assert session.get(Task, key).req_no == 1
