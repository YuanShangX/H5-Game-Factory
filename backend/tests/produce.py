"""Opt-in local acceptance driver using the normal Worker, live model and an explicit batch id."""

import argparse
import asyncio
import os
from uuid import UUID, uuid4

from sqlalchemy import select

from app.config import get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import IdeaSource, Plan, Task
from app.db.tasks import start_idea_batch
from app.harness.context import Harness
from app.logging_setup import configure_logging
from app.production import handlers
from app.workflow.checkpoints import checkpoints
from app.workflow.commands import Instruction, send_command
from app.workflow.graph import Workflow
from app.workflow.worker import Worker


def main():
    parser = argparse.ArgumentParser(
        description="本机真实生产验收。使用持久化项目库并可能产生费用。"
    )
    parser.add_argument("batch", type=UUID)
    parser.add_argument("source")
    parser.add_argument("--steps", type=int, default=1)
    parser.add_argument("--approve", action="store_true")
    parser.add_argument("--gates", default="plan")
    args = parser.parse_args()
    if os.getenv("H5_LIVE_MODEL") != "1":
        parser.error("需要设置 H5_LIVE_MODEL=1 才会启动真实验收")
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = build_engine(settings.sqlalchemy_url)
    sessions = session_factory(engine)
    try:
        with sessions.begin() as db:
            idea = db.scalars(
                select(IdeaSource.idea_id)
                .where(IdeaSource.source_kind == "csv", IdeaSource.source_no == args.source)
                .distinct()
            ).one()
            (key,) = start_idea_batch(
                db, args.batch, [idea], mode="staged", gates=args.gates.split(",")
            )
        print("task", key, flush=True)
        with checkpoints(engine) as saver:
            worker = Worker(Workflow(Harness(sessions, settings, handlers()), saver))
            for index in range(args.steps + 1):
                with sessions.begin() as db:
                    task = db.get(Task, key)
                    print(
                        task.req_no,
                        task.step_no,
                        task.phase,
                        task.stage,
                        task.status,
                        task.reason,
                        task.candidate_build_id,
                        flush=True,
                    )
                    if task.status == "waiting_approval" and task.plan_id:
                        body = db.get(Plan, task.plan_id).body
                        print(
                            body["title"],
                            body["engine"],
                            [a["key"] for a in body["assets"]],
                            flush=True,
                        )
                    if index == args.steps:
                        break
                    if args.approve and index == 0 and task.status == "waiting_approval":
                        send_command(
                            db,
                            key,
                            Instruction(
                                command_id=uuid4(),
                                kind="approve",
                                req_no=task.req_no,
                                gate_id=task.resume_data["gate_id"],
                            ),
                        )
                claim = worker.claim(task_id=key)
                if not claim:
                    break
                asyncio.run(worker.process(claim))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
