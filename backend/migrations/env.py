"""Alembic entry point for online, offline and isolated test migrations."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection

from app.db.connection import build_engine
from app.db.models import Base

config = context.config
if config.config_file_name and "connection" not in config.attributes:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def run_online(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        dialect_name="postgresql",
        # No DBAPI consumes an exported script. Keep PL/pgSQL's literal % intact.
        dialect_opts={"paramstyle": "named"},
        target_metadata=Base.metadata,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()
elif "connection" in config.attributes:
    run_online(config.attributes["connection"])
else:
    engine = build_engine()
    try:
        with engine.connect() as connection:
            run_online(connection)
    finally:
        engine.dispose()
