"""Plans, per-build asset manifests, evidence and accepted ZIPs."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, CreatedAt, Digest, GeneratedId, JsonList


class Plan(Base):
    __tablename__ = "plans"
    __table_args__ = (
        UniqueConstraint("task_id", "req_no", "id"),
        ForeignKeyConstraint(
            ["task_id", "req_no", "run_id"], ["runs.task_id", "runs.req_no", "runs.id"]
        ),
    )

    id: Mapped[GeneratedId]
    task_id: Mapped[UUID]
    req_no: Mapped[int]
    run_id: Mapped[UUID]
    body: Mapped[dict[str, Any]]
    frozen_at: Mapped[datetime | None]


class TestCase(Base):
    __tablename__ = "test_cases"
    __table_args__ = (CheckConstraint("scope IN ('all','prototype','polish','package')"),)

    plan_id: Mapped[UUID] = mapped_column(ForeignKey("plans.id"), primary_key=True)
    case_key: Mapped[str] = mapped_column(primary_key=True)
    scope: Mapped[str]
    required: Mapped[bool] = mapped_column(server_default=text("true"))
    scenario: Mapped[dict[str, Any]]


class Asset(Base):
    __tablename__ = "assets"
    __table_args__ = (Index("assets_by_digest", "digest"),)

    id: Mapped[GeneratedId]
    path: Mapped[str]
    digest: Mapped[Digest]
    source: Mapped[str]
    usage_terms: Mapped[str]
    permitted: Mapped[bool] = mapped_column(server_default=text("false"))
    operation_id: Mapped[UUID | None] = mapped_column(ForeignKey("operations.id"))
    created_at: Mapped[CreatedAt]


class Build(Base):
    __tablename__ = "builds"
    __table_args__ = (
        CheckConstraint("version_no > 0"),
        CheckConstraint("kind IN ('preview','zip')"),
        CheckConstraint("(kind = 'zip') = (source_test_run_id IS NOT NULL)"),
        CheckConstraint("(kind = 'zip') = (source_preview_id IS NOT NULL)"),
        CheckConstraint("source_preview_id IS DISTINCT FROM id"),
        ForeignKeyConstraint(["task_id", "game_id"], ["tasks.id", "tasks.game_id"]),
        ForeignKeyConstraint(
            ["task_id", "req_no", "plan_id"], ["plans.task_id", "plans.req_no", "plans.id"]
        ),
        ForeignKeyConstraint(
            ["task_id", "req_no", "run_id"], ["runs.task_id", "runs.req_no", "runs.id"]
        ),
        UniqueConstraint("game_id", "version_no"),
        UniqueConstraint("game_id", "id"),
        UniqueConstraint("task_id", "req_no", "plan_id", "id"),
        UniqueConstraint("task_id", "req_no", "plan_id", "id", "digest"),
        ForeignKeyConstraint(
            ["task_id", "req_no", "plan_id", "source_preview_id"],
            ["builds.task_id", "builds.req_no", "builds.plan_id", "builds.id"],
            name="fk_build_preview",
        ),
        ForeignKeyConstraint(
            ["source_preview_id", "source_test_run_id"],
            ["test_runs.build_id", "test_runs.id"],
            name="fk_build_source_test",
            use_alter=True,
        ),
        Index("builds_by_source", "source_preview_id", postgresql_where=text("kind = 'zip'")),
    )

    id: Mapped[GeneratedId]
    game_id: Mapped[UUID]
    version_no: Mapped[int]
    task_id: Mapped[UUID]
    req_no: Mapped[int]
    plan_id: Mapped[UUID]
    run_id: Mapped[UUID]
    kind: Mapped[str]
    source_preview_id: Mapped[UUID | None]
    source_test_run_id: Mapped[UUID | None]
    git_commit: Mapped[str]
    path: Mapped[str] = mapped_column(unique=True)
    digest: Mapped[Digest]
    boot_ok: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[CreatedAt]


class BuildAsset(Base):
    __tablename__ = "build_assets"
    __table_args__ = (Index("asset_usage", "asset_id"),)

    build_id: Mapped[UUID] = mapped_column(ForeignKey("builds.id"), primary_key=True)
    package_path: Mapped[str] = mapped_column(primary_key=True)
    asset_id: Mapped[UUID] = mapped_column(ForeignKey("assets.id"))


class TestRun(Base):
    __tablename__ = "test_runs"
    __table_args__ = (
        CheckConstraint("scope IN ('prototype','polish','package')"),
        CheckConstraint("jsonb_typeof(blockers) = 'array'"),
        CheckConstraint("sealed_at IS NULL OR report_path IS NOT NULL"),
        ForeignKeyConstraint(
            ["task_id", "req_no", "run_id"], ["runs.task_id", "runs.req_no", "runs.id"]
        ),
        ForeignKeyConstraint(
            ["task_id", "req_no", "plan_id", "build_id", "observed_digest"],
            ["builds.task_id", "builds.req_no", "builds.plan_id", "builds.id", "builds.digest"],
        ),
        UniqueConstraint("plan_id", "id"),
        UniqueConstraint("build_id", "id"),
    )

    id: Mapped[GeneratedId]
    task_id: Mapped[UUID]
    req_no: Mapped[int]
    plan_id: Mapped[UUID]
    build_id: Mapped[UUID]
    run_id: Mapped[UUID] = mapped_column(unique=True)
    observed_digest: Mapped[Digest]
    scope: Mapped[str]
    environment: Mapped[dict[str, Any]]
    blockers: Mapped[JsonList]
    report_path: Mapped[str | None]
    sealed_at: Mapped[datetime | None]


class TestResult(Base):
    __tablename__ = "test_results"
    __table_args__ = (
        CheckConstraint("outcome IN ('pass','fail','unknown')"),
        ForeignKeyConstraint(["plan_id", "test_run_id"], ["test_runs.plan_id", "test_runs.id"]),
        ForeignKeyConstraint(
            ["plan_id", "case_key"], ["test_cases.plan_id", "test_cases.case_key"]
        ),
    )

    test_run_id: Mapped[UUID] = mapped_column(primary_key=True)
    plan_id: Mapped[UUID]
    case_key: Mapped[str] = mapped_column(primary_key=True)
    outcome: Mapped[str]
    actual: Mapped[dict[str, Any]]
    evidence_path: Mapped[str]


class Release(Base):
    __tablename__ = "releases"
    __table_args__ = (
        ForeignKeyConstraint(["game_id", "build_id"], ["builds.game_id", "builds.id"]),
        ForeignKeyConstraint(["build_id", "test_run_id"], ["test_runs.build_id", "test_runs.id"]),
        UniqueConstraint("game_id", "build_id"),
        Index("library_recent", text("accepted_at DESC"), "build_id"),
    )

    build_id: Mapped[UUID] = mapped_column(primary_key=True)
    game_id: Mapped[UUID]
    test_run_id: Mapped[UUID] = mapped_column(unique=True)
    accepted_at: Mapped[CreatedAt]
