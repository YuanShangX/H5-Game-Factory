"""Durable queue and execution history. Constraints guard cross-task ownership."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import TASK_STAGE, Base, CreatedAt, Digest, GeneratedId, JsonList, JsonObject


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','waiting_selection','waiting_approval','paused',"
            "'needs_review','skipped','shelved','delivered','cancelled','failed')"
        ),
        CheckConstraint("phase IN ('prototype','polish')"),
        CheckConstraint("req_no > 0"),
        CheckConstraint("step_no > 0"),
        CheckConstraint("event_seq >= 0"),
        CheckConstraint("(status = 'running') = (active_run_id IS NOT NULL)"),
        CheckConstraint("(status = 'running') = (lease_until IS NOT NULL)"),
        CheckConstraint("candidate_build_id IS NULL OR plan_id IS NOT NULL"),
        UniqueConstraint("batch_id", "game_id"),
        UniqueConstraint("id", "game_id"),
        ForeignKeyConstraint(
            ["id", "req_no"],
            ["requirements.task_id", "requirements.req_no"],
            name="fk_task_requirement",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["id", "req_no", "step_no", "active_run_id"],
            ["runs.task_id", "runs.req_no", "runs.step_no", "runs.id"],
            name="fk_task_active_run",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["id", "req_no", "plan_id"],
            ["plans.task_id", "plans.req_no", "plans.id"],
            name="fk_task_plan",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["id", "req_no", "plan_id", "candidate_build_id"],
            ["builds.task_id", "builds.req_no", "builds.plan_id", "builds.id"],
            name="fk_task_candidate",
            use_alter=True,
        ),
        Index(
            "one_open_task_per_game",
            "game_id",
            unique=True,
            postgresql_where=text(
                "status NOT IN ('skipped','shelved','delivered','cancelled','failed')"
            ),
        ),
        Index("queue_ready", "ready_at", "id", postgresql_where=text("status = 'queued'")),
        Index("queue_expired", "lease_until", postgresql_where=text("status = 'running'")),
        Index("batch_progress", "batch_id", "status"),
    )

    id: Mapped[GeneratedId]
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("batches.id"))
    game_id: Mapped[UUID] = mapped_column(ForeignKey("games.id"))
    status: Mapped[str] = mapped_column(server_default="queued")
    stage: Mapped[str] = mapped_column(TASK_STAGE, server_default="evaluate")
    phase: Mapped[str] = mapped_column(server_default="prototype")
    req_no: Mapped[int] = mapped_column(server_default="1")
    step_no: Mapped[int] = mapped_column(BigInteger, server_default="1")
    plan_id: Mapped[UUID | None]
    candidate_build_id: Mapped[UUID | None]
    active_run_id: Mapped[UUID | None]
    lease_until: Mapped[datetime | None]
    ready_at: Mapped[CreatedAt]
    admitted_at: Mapped[datetime | None]
    reason: Mapped[str | None]
    resume_data: Mapped[JsonObject]
    event_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    created_at: Mapped[CreatedAt]


class TaskSettings(Base):
    """Private, encrypted execution settings. Never part of the task's API projection."""

    __tablename__ = "task_settings"
    __table_args__ = (CheckConstraint("octet_length(protected) BETWEEN 1 AND 262144"),)

    task_id: Mapped[UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    protected: Mapped[bytes] = mapped_column(deferred=True)
    created_at: Mapped[CreatedAt]


class Requirement(Base):
    __tablename__ = "requirements"
    __table_args__ = (
        CheckConstraint("req_no > 0"),
        ForeignKeyConstraint(["task_id", "game_id"], ["tasks.id", "tasks.game_id"]),
        ForeignKeyConstraint(
            ["game_id", "base_build_id"],
            ["builds.game_id", "builds.id"],
            name="fk_requirement_base",
            use_alter=True,
        ),
    )

    task_id: Mapped[UUID] = mapped_column(primary_key=True)
    game_id: Mapped[UUID]
    req_no: Mapped[int] = mapped_column(primary_key=True)
    base_build_id: Mapped[UUID | None]
    user_text: Mapped[str]
    constraints_json: Mapped[JsonList]
    created_at: Mapped[CreatedAt]


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint("step_no > 0"),
        CheckConstraint("phase IN ('prototype','polish')"),
        CheckConstraint(
            "status IN ('running','completed','interrupted','expired','obsolete','error')"
        ),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)"),
        ForeignKeyConstraint(
            ["task_id", "req_no"], ["requirements.task_id", "requirements.req_no"]
        ),
        UniqueConstraint("task_id", "id"),
        UniqueConstraint("task_id", "req_no", "id"),
        UniqueConstraint("task_id", "req_no", "step_no", "id"),
        Index(
            "one_running_attempt",
            "task_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[GeneratedId]
    task_id: Mapped[UUID]
    req_no: Mapped[int]
    step_no: Mapped[int] = mapped_column(BigInteger)
    stage: Mapped[str] = mapped_column(TASK_STAGE)
    phase: Mapped[str]
    worker_id: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="running")
    thread_id: Mapped[str]
    checkpoint_id: Mapped[str | None]
    result: Mapped[dict[str, Any] | None]
    started_at: Mapped[CreatedAt]
    finished_at: Mapped[datetime | None]


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'selection' AND outcome IN ('recommend','skip')) OR "
            "(kind = 'prototype' AND outcome IN ('polish','adjust','shelve'))"
        ),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    kind: Mapped[str]
    outcome: Mapped[str]
    rationale: Mapped[str]
    evidence: Mapped[JsonObject]


class Operation(Base):
    __tablename__ = "operations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('reserved','submitted','unknown','succeeded','failed','cancelled')"
        ),
        CheckConstraint("reserved_cost >= 0"),
        CheckConstraint("actual_cost >= 0"),
        UniqueConstraint("task_id", "req_no", "step_no", "op_key"),
        UniqueConstraint("provider", "external_id"),
        ForeignKeyConstraint(
            ["task_id", "req_no", "step_no", "first_run_id"],
            ["runs.task_id", "runs.req_no", "runs.step_no", "runs.id"],
        ),
    )

    id: Mapped[GeneratedId]
    task_id: Mapped[UUID]
    req_no: Mapped[int]
    step_no: Mapped[int] = mapped_column(BigInteger)
    first_run_id: Mapped[UUID]
    op_key: Mapped[str]
    input_hash: Mapped[Digest]
    provider: Mapped[str]
    external_id: Mapped[str | None]
    status: Mapped[str]
    reserved_cost: Mapped[Decimal] = mapped_column(Numeric(18, 6), server_default="0")
    actual_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    result: Mapped[dict[str, Any] | None]
    updated_at: Mapped[CreatedAt]


class Command(Base):
    __tablename__ = "commands"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('change','rollback','pause','resume','approve','cancel','resolve')"
        ),
        CheckConstraint("status IN ('received','applied','rejected')"),
    )

    task_id: Mapped[UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    command_id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]]
    status: Mapped[str]
    receipt: Mapped[dict[str, Any]]
    created_at: Mapped[CreatedAt]


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint("seq > 0"),
        ForeignKeyConstraint(["task_id", "run_id"], ["runs.task_id", "runs.id"]),
    )

    task_id: Mapped[UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[UUID | None]
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]]
    created_at: Mapped[CreatedAt]
