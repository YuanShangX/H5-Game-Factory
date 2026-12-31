"""Local database inspection and catalog import commands."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .connection import BACKEND, build_engine, session_factory
from .ideas import import_file
from .models import Base, Idea, IdeaSource

DEFAULT_CATALOG = BACKEND.parent.parent / "source" / "ideas" / "创意玩法清单.csv"


def status(session: Session) -> dict:
    conn = session.connection()
    inspector = inspect(conn)
    tables = set(inspector.get_table_names())
    missing = sorted(set(Base.metadata.tables) - tables)
    has_view = "passed_tests" in inspector.get_view_names()
    revision = MigrationContext.configure(conn).get_current_revision()
    head = ScriptDirectory.from_config(Config(str(BACKEND / "alembic.ini"))).get_current_head()
    result = {
        "database": session.scalar(select(func.current_database())),
        "revision": revision,
        "head": head,
        "ready": revision == head and not missing and has_view,
        "business_tables": len(Base.metadata.tables) - len(missing),
        "missing_tables": missing,
        "passed_tests_view": has_view,
    }
    if {"ideas", "idea_sources"} <= tables:
        result["ideas"] = session.scalar(select(func.count()).select_from(Idea))
        result["sources"] = session.scalar(select(func.count()).select_from(IdeaSource))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="H5 Game Factory 数据库")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="查看数据库迁移、表、视图和创意数量")
    importer = commands.add_parser("import-ideas", help="完整校验并导入 CSV 或 JSON 创意清单")
    importer.add_argument("path", type=Path, nargs="?", default=DEFAULT_CATALOG)
    args = parser.parse_args()
    try:
        engine = build_engine()
        try:
            with session_factory(engine).begin() as session:
                if args.command == "status":
                    result = status(session)
                else:
                    result = asdict(import_file(session, args.path))
        finally:
            engine.dispose()
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    except SQLAlchemyError as exc:
        parser.error(f"数据库操作失败（{type(exc).__name__}），请检查连接配置、迁移版本及数据约束")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ready", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
