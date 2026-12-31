"""Keep LangGraph migrations separate from Alembic and off the asyncio event loop."""

import asyncio
from contextlib import contextmanager

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection, sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import Engine


class WorkerSaver(PostgresSaver):
    """Psycopg's native async connection requires a selector loop on Windows.

    Playwright and subprocesses require the proactor loop there. Run the official
    synchronous saver in worker threads, using the saver's built-in connection lock.
    """

    async def aget_tuple(self, config):
        return await asyncio.to_thread(self.get_tuple, config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def alist(self, config, **kwargs):
        rows = await asyncio.to_thread(lambda: list(self.list(config, **kwargs)))
        for item in rows:
            yield item


@contextmanager
def checkpoints(engine: Engine, *, schema: str | None = "h5_workflow"):
    args, kwargs = engine.dialect.create_connect_args(engine.url)
    kwargs.update(autocommit=True, prepare_threshold=0, row_factory=dict_row)
    kwargs.setdefault("connect_timeout", 10)
    with Connection.connect(*args, **kwargs) as connection:
        connection.execute("SELECT pg_advisory_lock(hashtext('h5-checkpoint-setup'))")
        try:
            if schema:
                identifier = sql.Identifier(schema)
                connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(identifier))
                connection.execute(sql.SQL("SET search_path TO {}").format(identifier))
            WorkerSaver(connection).setup()
        finally:
            connection.execute("SELECT pg_advisory_unlock(hashtext('h5-checkpoint-setup'))")

    def select_schema(connection):
        if schema:
            connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))

    # Saver serializes checkpoint transactions with its own lock. A one-connection
    # pool can replace a broken connection without losing the dedicated schema.
    with ConnectionPool(
        *args,
        kwargs=kwargs,
        min_size=0,
        max_size=1,
        num_workers=1,
        check=ConnectionPool.check_connection,
        configure=select_schema,
        open=False,
        timeout=12,
    ) as pool:
        yield WorkerSaver(pool)
