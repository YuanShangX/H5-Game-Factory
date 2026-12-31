"""Atomic local configuration shared between the API and independent Worker processes."""

import base64
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app import task_settings
from app.config import Settings
from app.db.models import TaskSettings
from app.errors import AppError
from app.harness.files import atomic_write, checked, fingerprint, sha
from app.providers import Options, Providers

_MAX_FILE = 4 * 1024 * 1024


def location(base: Settings):
    return checked(base.data_root, "settings/runtime.json")


@dataclass(frozen=True)
class Runtime:
    book: Providers
    revision: str
    source: Literal["environment", "legacy", "saved"]

    def check(self, revision: str):
        if revision != self.revision:
            raise AppError(409, "settings_conflict", "配置已由其他窗口更新，请重新读取后再修改")


def read_runtime(base: Settings) -> Runtime:
    path = location(base)
    try:
        try:
            with path.open("rb") as fp:
                raw = fp.read(_MAX_FILE + 1)
        except FileNotFoundError:
            opts = Options.from_settings(base)
            source = "environment"
        else:
            if len(raw) > _MAX_FILE:
                raise ValueError
            content = json.loads(raw)
            if isinstance(content, dict) and content.get("version") == 2:
                data = base64.b64decode(content["protected"], validate=True)
                book = Providers.open(data, "workspace")
                return Runtime(book, sha(raw), "saved")
            opts = Options.model_validate(content)
            source = "legacy"
        book = Providers.initial(base, opts)
        book.check_public_fields(book)
        # A v1 caller without connection details can still submit its options revision.
        revision = (
            fingerprint(book.public())
            if base.llm_base_url or base.image_base_url
            else opts.revision
        )
        return Runtime(book, revision, source)
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        raise AppError(
            503, "settings_file", "本机运行配置无法读取，请核对 settings/runtime.json"
        ) from None


def load_options(base: Settings) -> Options:
    return read_runtime(base).book.options


def active_settings(base: Settings) -> Settings:
    return read_runtime(base).book.settings(base)


def _for_update(db: Session, base: Settings) -> Runtime:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('h5-local-settings'))"))
    return read_runtime(base)


def _save(
    sessions: sessionmaker[Session],
    base: Settings,
    update: Callable[[Runtime], Providers | None],
) -> Runtime:
    path = location(base)
    staged = path.with_name(f"{uuid4().hex}.pending")
    published = False
    try:
        with sessions.begin() as db:
            original = _for_update(db, base)
            book = update(original)
            if book is None:
                return original
            book.check_public_fields(original.book)
            data = base64.b64encode(book.seal("workspace")).decode("ascii")
            raw = json.dumps({"version": 2, "protected": data}).encode()
            if len(raw) > _MAX_FILE:
                raise AppError(413, "settings_size", "配置超出容量限制，请减少供应商数量")
            atomic_write(staged, raw, replace=True)
            if original.source != "saved":
                task_settings.pin_legacy(db, original.book)
            task_settings.retire(db)
        # A failed DB commit must leave the old file in use. A worker between the two
        # transactions pins that old version. A concurrent editor must win at most once.
        with sessions.begin() as db:
            _for_update(db, base).check(original.revision)
            staged.replace(path)
            published = True
    except SQLAlchemyError:
        if not published:
            raise AppError(
                503, "settings_database", "数据库无法确认原任务配置，未发布新设置"
            ) from None
        # The final transaction held a read lock only. All prior snapshots are durable
        # and the file replacement has already succeeded.
    except OSError:
        raise AppError(503, "settings_write", "本机运行配置写入失败，原配置未改变") from None
    finally:
        if not published:
            with suppress(OSError):
                staged.unlink(missing_ok=True)
    return Runtime(book, sha(raw), "saved")


def save_options(
    sessions: sessionmaker[Session], base: Settings, revision: str, options: Options
) -> Runtime:
    """Preserve the old settings API without allowing it to set endpoints or secrets."""

    def update(current: Runtime) -> Providers | None:
        if current.book.options == options and current.source == "saved":
            return None
        current.check(revision)
        return current.book.with_options(options)

    return _save(sessions, base, update)


def save_providers(
    sessions: sessionmaker[Session],
    base: Settings,
    revision: str,
    book: Providers,
    removed: set[UUID],
) -> Runtime:
    def update(current: Runtime) -> Providers:
        current.check(revision)
        return book.resolve(current.book, removed)

    return _save(sessions, base, update)


def lock_settings_for_read(db: Session) -> None:
    # Acquire this shared lock before taking a task row lock. A change and a first claim
    # cannot interleave. Different Workers can still use FOR UPDATE SKIP LOCKED concurrently.
    db.execute(text("SELECT pg_advisory_xact_lock_shared(hashtext('h5-local-settings'))"))


def bind_task(db: Session, base: Settings, task_id: UUID) -> None:
    if db.get(TaskSettings, task_id) is None:
        task_settings.pin(db, task_id, read_runtime(base).book)


def budget_values(body, settings: Settings) -> dict:
    # Keep omission distinct from an explicit unlimited cap. The creation request
    # remains idempotent even if local defaults are subsequently edited.
    omitted = {"currency", "budget"} - body.model_fields_set
    values = body.model_dump()
    if "currency" in omitted:
        values["currency"] = settings.default_unit
    if "budget" in omitted:
        if settings.default_budget is not None and values["currency"] != settings.default_unit:
            raise AppError(422, "budget_unit", "更换计费单位时请明确填写预算上限或选择不限")
        values["budget"] = settings.default_budget
    return {**values, "default_fields": frozenset(omitted)}
