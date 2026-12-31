from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.db.models import Operation, Task
from app.db.operations import BudgetExceeded, record_operation, reserve_operation
from app.db.tasks import claim_step, set_paused, start_idea_batch


def _reserve(session, claim, amount="6", *, digest="a" * 64, key="assets:cat"):
    return reserve_operation(
        session, claim, op_key=key, provider="fake", input_hash=digest, amount=Decimal(amount)
    )


def test_concurrent_reservations_share_budget(sessions, ideas):
    with sessions.begin() as session:
        start_idea_batch(session, uuid4(), ideas, budget=Decimal("10"), currency="CNY")
        claims = [claim_step(session, "one"), claim_step(session, "two")]
    ready = Barrier(2)

    def compete(claim):
        try:
            with sessions.begin() as session:
                session.connection()
                ready.wait(timeout=10)
                return _reserve(session, claim)
        except BudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, claims))
    assert results.count(None) == 1
    with sessions.begin() as session:
        assert session.scalar(select(func.sum(Operation.reserved_cost))) == Decimal("6")
        winner = results[1 - results.index(None)]
        loser = claims[results.index(None)]
        assert record_operation(
            session, winner.operation_id, status="succeeded", actual_cost=Decimal("4")
        )
        assert _reserve(session, loser).created
        assert session.scalar(select(func.sum(Operation.reserved_cost))) == Decimal("6")
        assert session.scalar(select(func.sum(Operation.actual_cost))) == Decimal("4")


def test_unknown_call_and_late_receipt_after_pause(sessions, ideas):
    with sessions.begin() as session:
        start_idea_batch(session, uuid4(), ideas[:1])
        claim = claim_step(session, "worker")
        reservation = _reserve(session, claim)
        replay = _reserve(session, claim)
        assert reservation.created and not replay.created
        assert replay.operation_id == reservation.operation_id
        with pytest.raises(ValueError, match="输入摘要"):
            _reserve(session, claim, digest="b" * 64)
        key = reservation.operation_id
        assert record_operation(session, key, status="submitted", external_id="123")
        assert not record_operation(session, key, status="submitted", external_id="123")
        assert record_operation(session, key, status="unknown")
        assert not _reserve(session, claim).created
        set_paused(session, claim.task_id, uuid4(), 1, paused=True)
        set_paused(session, claim.task_id, uuid4(), 1, paused=False)
        assert session.get(Task, claim.task_id).status == "needs_review"
        with pytest.raises(ValueError, match="执行已失效"):
            _reserve(session, claim, key="new")
        assert session.get(Operation, key).reserved_cost == Decimal("6")
    with sessions.begin() as session:
        assert record_operation(session, key, status="succeeded", actual_cost=Decimal("4.25"))
        assert not record_operation(session, key, status="succeeded", actual_cost=Decimal("4.25"))
        with pytest.raises(ValueError, match="已结算"):
            record_operation(session, key, status="succeeded", actual_cost=Decimal("1.00"))
        op = session.get(Operation, key)
        assert op.actual_cost == Decimal("4.25") and op.reserved_cost == 0
        assert op.external_id == "123"
        assert session.get(Task, claim.task_id).status == "needs_review"
        assert session.scalar(select(func.count()).select_from(Operation)) == 1
