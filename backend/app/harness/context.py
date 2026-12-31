"""A short-lived step context. Never keep a transaction open across a tool or model call."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.gateway import Gateway, Record
from app.config import Settings
from app.db.models import Batch, Build, Game, Idea, Plan, Requirement, Task
from app.db.tasks import Claim, _event
from app.errors import AppError
from app.harness.project import Project
from app.task_settings import for_task


class Obsolete(AppError):
    def __init__(self):
        super().__init__(409, "obsolete_step", "执行权已撤销或过期")


def authorized(session: Session, claim: Claim, *, lock: bool = True) -> Task:
    stmt = (
        select(Task)
        .where(
            Task.id == claim.task_id,
            Task.status == "running",
            Task.active_run_id == claim.run_id,
            Task.req_no == claim.req_no,
            Task.step_no == claim.step_no,
            Task.phase == claim.phase,
            Task.stage == claim.stage,
            Task.lease_until > func.clock_timestamp(),
        )
        .execution_options(populate_existing=True)
    )
    task = session.scalar(stmt.with_for_update() if lock else stmt)
    if task is None:
        raise Obsolete()
    return task


class StepResult(Record):
    outcome: str = Field(min_length=1, max_length=48)
    summary: str = Field(min_length=1, max_length=2000)
    data: dict[str, Any] = Field(default_factory=dict)
    evidence: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class Context:
    sessions: sessionmaker[Session]
    settings: Settings
    gateway: Gateway
    claim: Claim
    game_id: UUID
    idea: str
    requirement: Requirement
    batch: Batch
    plan: Plan | None
    candidate: Build | None
    baseline: Build | None
    resume: dict

    @classmethod
    def load(cls, sessions, settings: Settings, claim: Claim, gateway: Gateway | None = None):
        with sessions.begin() as db:
            task = authorized(db, claim, lock=False)
            settings = for_task(db, settings, task.id)
            req = db.get(Requirement, (task.id, task.req_no))
            idea = db.scalar(
                select(Idea.description)
                .join(Game, Game.idea_id == Idea.id)
                .where(Game.id == task.game_id)
            )
            baseline_id = task.resume_data.get("base_build_id") or req.base_build_id
            baseline = db.get(Build, UUID(str(baseline_id))) if baseline_id else None
            if baseline_id and (not baseline or baseline.game_id != task.game_id):
                raise AppError(409, "invalid_baseline", "起始版本与游戏不匹配")
            return cls(
                sessions,
                settings,
                gateway or Gateway(settings),
                claim,
                task.game_id,
                idea,
                req,
                db.get(Batch, task.batch_id),
                db.get(Plan, task.plan_id) if task.plan_id else None,
                db.get(Build, task.candidate_build_id) if task.candidate_build_id else None,
                baseline,
                dict(task.resume_data),
            )

    def check(self):
        with self.sessions.begin() as db:
            authorized(db, self.claim, lock=False)

    def emit(self, kind: str, **payload):
        with self.sessions.begin() as db:
            task = authorized(db, self.claim)
            _event(db, task, kind, run_id=self.claim.run_id, **payload)

    def checkout(self) -> Project:
        self.check()
        if self.claim.stage != "develop":
            raise AppError(403, "stage_permission", "当前阶段不能修改游戏工程")
        return Project.create(
            self.settings.data_root,
            self.game_id,
            self.claim.task_id,
            self.claim.run_id,
            self.resume.get("repair_commit")
            or (self.baseline.git_commit if self.baseline else None),
            self.settings.source_limit,
        )


Handler = Callable[[Context], Awaitable[StepResult]]


class Harness:
    def __init__(
        self,
        sessions,
        settings: Settings,
        handlers: dict[str, Handler],
        *,
        gateway: Gateway | None = None,
    ):
        self.sessions = sessions
        self.settings = settings
        self.handlers = dict(handlers)
        # An explicitly injected adapter owns its connection. The normal worker creates
        # a fresh Gateway from the task's snapshot in Context.load.
        self.gateway = gateway

    async def run_step(self, claim: Claim) -> StepResult:
        handler = self.handlers.get(claim.stage)
        if handler is None:
            raise AppError(503, "step_unavailable", "该阶段尚未配置执行器")
        context = await asyncio.to_thread(
            Context.load, self.sessions, self.settings, claim, self.gateway
        )
        try:
            async with asyncio.timeout(context.settings.step_timeout):
                result = StepResult.model_validate(await handler(context))
                await asyncio.to_thread(context.check)
                return result
        except TimeoutError:
            raise AppError(504, "step_timeout", "阶段执行超时，需核对调用记录") from None
