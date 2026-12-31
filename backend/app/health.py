"""Database-backed readiness checks. Liveness deliberately never connects to PostgreSQL."""

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import SQLAlchemyError

from app.db.connection import BACKEND
from app.db.models import Base
from app.errors import AppError


def expected_migration() -> str:
    config = Config(str(BACKEND / "alembic.ini"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if not head:
        raise RuntimeError("database has no migration head")
    return head


def inspect_readiness(engine: Engine) -> dict[str, str]:
    """Check PostgreSQL access, all mapped tables, the release view and exact migration head."""
    try:
        expected = expected_migration()
    except Exception as error:
        raise AppError(503, "database_not_ready", "服务端迁移定义尚未就绪") from error
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            inspector = inspect(connection)
            available = set(inspector.get_table_names())
            missing = sorted(set(Base.metadata.tables) - available)
            views = set(inspector.get_view_names())
            if "alembic_version" not in available:
                applied = None
            else:
                applied = connection.scalar(text("SELECT version_num FROM alembic_version"))
    except SQLAlchemyError as error:
        raise AppError(503, "database_unavailable", "数据库当前不可用") from error
    except Exception as error:
        # Missing migration metadata, schema permissions and incomplete bootstraps are safe failures.
        raise AppError(503, "database_not_ready", "数据库迁移或权限尚未就绪") from error
    if (
        missing
        or "alembic_version" not in available
        or "passed_tests" not in views
        or applied != expected
    ):
        raise AppError(
            503,
            "database_not_ready",
            "数据库迁移尚未完成",
            details={
                "applied_revision": applied,
                "expected_revision": expected,
                "missing_tables": missing,
                "passed_tests_view": "passed_tests" in views,
            },
        )
    return {"status": "ready", "migration": applied}
