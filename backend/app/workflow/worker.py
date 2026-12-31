"""Lease renewal, cooperative cancellation, recovery and queue fairness."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from uuid import UUID, uuid4

from app.db.operations import BudgetExceeded
from app.db.tasks import Claim, claim_step, recover_expired, renew_lease
from app.errors import AppError
from app.harness.context import Obsolete
from app.runtime import bind_task, lock_settings_for_read
from app.workflow.graph import Workflow
from app.workflow.reconciliation import recover_receipts
from app.workflow.selection import allocate
from app.workflow.transitions import fail_step, record_discard

logger = logging.getLogger("app.worker")


class Worker:
    def __init__(self, flow: Workflow, worker_id: str | None = None, *, lease_seconds: int = 60):
        self.flow = flow
        self.sessions = flow.sessions
        self.name = worker_id or "worker-" + uuid4().hex[:10]
        self.lease_seconds = lease_seconds

    def expire(self):
        with self.sessions.begin() as db:
            return recover_expired(db)

    def claim(self, *, task_id: UUID | None = None) -> Claim | None:
        # A directed run must never allocate or claim work in an unrelated batch.
        if task_id is None:
            with self.sessions.begin() as db:
                allocate(db)
        with self.sessions.begin() as db:
            lock_settings_for_read(db)
            claim = claim_step(
                db,
                self.name,
                self.lease_seconds,
                stages=tuple(self.flow.harness.handlers),
                task_id=task_id,
            )
            if claim is not None:
                bind_task(db, self.flow.harness.settings, claim.task_id)
            return claim

    def renew(self, claim):
        with self.sessions.begin() as db:
            return renew_lease(db, claim, self.lease_seconds)

    async def _monitor(self, claim: Claim):
        while True:
            await asyncio.sleep(min(2.0, self.lease_seconds / 3))
            if not await asyncio.to_thread(self.renew, claim):
                return

    async def process(self, claim: Claim):
        execution = asyncio.create_task(self.flow.run(claim))
        monitor = asyncio.create_task(self._monitor(claim))
        try:
            done, _ = await asyncio.wait((execution, monitor), return_when=asyncio.FIRST_COMPLETED)
            if monitor in done:
                await monitor
                if not execution.done():
                    await asyncio.to_thread(record_discard, self.sessions, claim)
                    return
            await execution
        except Obsolete:
            await asyncio.to_thread(record_discard, self.sessions, claim)
            return
        except BudgetExceeded as error:
            await asyncio.to_thread(
                fail_step,
                self.sessions,
                claim,
                AppError(409, "budget", "批次剩余预算不足。" + str(error)),
            )
        except AppError as error:
            await asyncio.to_thread(
                fail_step,
                self.sessions,
                claim,
                error,
                retry=error.code in {"browser_interrupted", "storage_busy"},
            )
        except Exception:
            logger.exception("worker step failed")
            await asyncio.to_thread(
                fail_step,
                self.sessions,
                claim,
                AppError(500, "worker_error", "执行异常，请核对记录"),
            )
        finally:
            for pending in (execution, monitor):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(execution, monitor, return_exceptions=True)

    async def once(
        self, *, remote_recovery: bool = True, can_claim: Callable[[], bool] | None = None
    ):
        expired = await asyncio.to_thread(self.expire)
        if expired:
            await recover_receipts(
                self.sessions, self.flow.harness.settings, expired, remote=remote_recovery
            )
        # A receipt lookup may have outlived a request to stop taking new work.
        if can_claim is not None and not can_claim():
            return False
        claim = await asyncio.to_thread(self.claim)
        if claim is None:
            return False
        await self.process(claim)
        return True

    async def serve(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                if await self.once():
                    continue
            except Exception:
                logger.exception("queue unavailable")
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)
