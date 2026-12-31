"""Independent worker leases with graceful resizing and a separate receipt sweep."""

import asyncio
import json
import logging
from contextlib import suppress
from uuid import uuid4

from app.config import Settings
from app.errors import AppError
from app.harness.actions import drain_receipts
from app.harness.context import Harness
from app.harness.files import atomic_write, checked
from app.runtime import load_options
from app.workflow.control import live_pools
from app.workflow.graph import Workflow
from app.workflow.reconciliation import recover_receipts
from app.workflow.worker import Worker

logger = logging.getLogger("app.pool")


def capacity(base: Settings) -> int:
    return sum(state["capacity"] for state in live_pools(base).values())


async def _wait(stop: asyncio.Event, delay: float):
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=delay)


class WorkerPool:
    def __init__(
        self, sessions, settings: Settings, saver, handlers, *, workers: int | None = None
    ):
        if workers is not None and not 1 <= workers <= 12:
            raise ValueError("并发数需为 1 到 12")
        self.sessions = sessions
        self.base = settings
        self.saver = saver
        self.handlers = handlers
        self.fixed = workers
        self.name = uuid4().hex[:12]
        self.current = load_options(self.base)
        self.limit = workers or self.current.worker_count
        self.heartbeat = checked(self.base.data_root, f"workers/{self.name}.json")
        self.drain = self.heartbeat.with_suffix(".drain")

    def _accepting(self, stop: asyncio.Event) -> bool:
        if self.drain.is_file():
            stop.set()
        return not stop.is_set()

    async def _publish(self, *, draining: bool):
        data = {"capacity": 0 if draining else self.limit, "drainable": True, "draining": draining}
        await asyncio.to_thread(
            atomic_write, self.heartbeat, json.dumps(data).encode(), replace=True
        )

    async def _slot(self, index: int, stop: asyncio.Event):
        runner = Harness(self.sessions, self.base, self.handlers)
        worker = Worker(Workflow(runner, self.saver), f"{self.name}-{index + 1}")
        while not stop.is_set():
            if index >= self.limit:
                await _wait(stop, 1)
                continue
            try:
                # A slow provider GET belongs to the separate sweep. Each slot
                # can immediately use local receipts or claim another game.
                if await worker.once(
                    remote_recovery=False,
                    can_claim=lambda: self._accepting(stop) and index < self.limit,
                ):
                    continue
            except Exception:
                logger.exception("worker %s queue unavailable", index + 1)
            await _wait(stop, 1)

    async def _sweep(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                await recover_receipts(self.sessions, self.base)
            except Exception:
                logger.exception("receipt sweep interrupted")
            await _wait(stop, self.current.receipt_poll_seconds)

    async def serve(self, stop: asyncio.Event):
        started = 0
        async with asyncio.TaskGroup() as group:
            active = [group.create_task(self._sweep(stop))]
            while self._accepting(stop):
                try:
                    self.current = await asyncio.to_thread(load_options, self.base)
                    self.limit = self.fixed or self.current.worker_count
                    await self._publish(draining=False)
                    while started < self.limit:
                        active.append(group.create_task(self._slot(started, stop)))
                        started += 1
                except (AppError, OSError, ValueError):
                    self.limit = 0
                    logger.exception("settings or worker storage unavailable, pausing new leases")
                await _wait(stop, 2)

            async def finish():
                await asyncio.gather(*active)
                await drain_receipts()

            # Active steps keep their leases. A zero-capacity heartbeat distinguishes
            # a long drain from a crash, including while detached calls finish.
            running = group.create_task(finish())
            while not running.done():
                try:
                    await self._publish(draining=True)
                except OSError:
                    logger.exception("could not update draining heartbeat")
                await asyncio.wait({running}, timeout=2)
        # Only a clean exit acknowledges the request. An abrupt death leaves
        # an expiring heartbeat so callers cannot mistake it for a clean drain.
        self.heartbeat.unlink(missing_ok=True)
        self.drain.unlink(missing_ok=True)
