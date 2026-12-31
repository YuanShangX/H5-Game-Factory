"""Local shutdown leaves queued work untouched and finishes outstanding receipts."""

import asyncio
import json
import os
import time
from contextlib import suppress
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import Run, Task
from app.db.tasks import start_idea_batch
from app.errors import AppError
from app.harness.actions import Ticket, receive_once
from app.harness.context import StepResult
from app.workflow.checkpoints import checkpoints
from app.workflow.control import MAX_AGE, live_pools, request_drain, wait_stopped
from app.workflow.pool import WorkerPool, capacity


def test_drain_is_scoped_to_live_generations_and_does_not_force_a_timeout(tmp_path):
    settings = Settings(_env_file=None, data_root=tmp_path)
    assert request_drain(settings) == []
    root = tmp_path / "workers"
    root.mkdir()

    def heartbeat(data):
        path = root / (uuid4().hex[:12] + ".json")
        path.write_text(json.dumps(data))
        return path

    pulse = {"capacity": 2, "drainable": True}
    first, second, stale = [heartbeat(pulse) for _ in range(3)]
    old = time.time() - MAX_AGE - 1
    os.utime(stale, (old, old))
    for invalid in (None, {"capacity": True}, {"capacity": 15}):
        heartbeat(invalid)
    assert capacity(settings) == 4
    legacy = heartbeat({"capacity": 1})
    with pytest.raises(AppError, match="旧版"):
        request_drain(settings)
    assert not list(root.glob("*.drain"))
    legacy.unlink()
    pools = request_drain(settings)
    assert set(pools) == {first, second} == set(request_drain(settings))
    replacement = heartbeat(pulse)
    with pytest.raises(AppError, match="仍在等待"):
        wait_stopped(pools, 0)
    assert all(p.with_suffix(".drain").exists() for p in pools)
    assert not stale.with_suffix(".drain").exists()
    assert not replacement.with_suffix(".drain").exists()
    first.unlink()
    os.utime(second, (old, old))
    with pytest.raises(AppError, match="心跳已中断"):
        wait_stopped(pools, 0)
    second.unlink()
    wait_stopped(pools, 0)
    assert list(live_pools(settings)) == [replacement]


def test_drain_waits_for_step_and_detached_receipt_then_restart_claims_next(
    engine, sessions, tmp_path, ideas
):
    settings = Settings(_env_file=None, data_root=tmp_path, worker_count=1)
    with sessions.begin() as db:
        start_idea_batch(db, uuid4(), ideas)

    def statuses():
        with sessions() as db:
            return sorted(db.scalars(select(Task.status)))

    async def exercise(saver):
        started, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        receiving, delivered = asyncio.Event(), asyncio.Event()

        async def stage(ctx):
            started.set()
            await release.wait()
            return StepResult(outcome="skip", summary="已处理", data={"evidence": {"quality": 10}})

        async def receipt():
            receiving.set()
            await delivered.wait()

        pool = WorkerPool(sessions, settings, saver, {"evaluate": stage})
        running = asyncio.create_task(pool.serve(stop))
        try:
            await started.wait()
            assert capacity(settings) == 1 and statuses() == ["queued", "running"]
            # A provider can outlive the caller that owned the original lease.
            ticket = Ticket(uuid4(), None, "test", "a" * 64)
            caller = asyncio.create_task(receive_once(ticket, receipt()))
            await receiving.wait()
            caller.cancel()
            with suppress(asyncio.CancelledError):
                await caller
            targets = request_drain(settings)
            assert targets == [pool.heartbeat]
            await stop.wait()
            while capacity(settings):
                await asyncio.sleep(0.05)
            assert live_pools(settings)[pool.heartbeat]["draining"]
            assert request_drain(settings) == targets
            assert statuses() == ["queued", "running"]
            release.set()
            while statuses() != ["queued", "skipped"]:
                await asyncio.sleep(0.05)
            assert not running.done() and pool.heartbeat.exists()
            delivered.set()
            await asyncio.to_thread(wait_stopped, targets, 10)
        finally:
            stop.set()
            release.set()
            delivered.set()
            await asyncio.wait_for(running, 10)
        assert not pool.drain.exists() and not live_pools(settings)
        assert statuses() == ["queued", "skipped"]

        next_stop = asyncio.Event()
        next_pool = WorkerPool(sessions, settings, saver, {"evaluate": stage})
        restarted = asyncio.create_task(next_pool.serve(next_stop))
        try:
            while statuses() != ["skipped", "skipped"]:
                await asyncio.sleep(0.05)
        finally:
            next_stop.set()
            await asyncio.wait_for(restarted, 10)
        with sessions() as db:
            workers = list(db.scalars(select(Run.worker_id)))
            assert sorted(workers) == sorted([pool.name + "-1", next_pool.name + "-1"])

    async def run():
        with checkpoints(engine, schema=None) as saver:
            await asyncio.wait_for(exercise(saver), 35)

    asyncio.run(run())
