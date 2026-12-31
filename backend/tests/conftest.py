"""One private schema per test, with no public fallback on the search path."""

import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.connection import BACKEND, build_engine, database_url, session_factory


@pytest.fixture
def empty_engine():
    override = os.environ.get("H5_TEST_DATABASE_URL")
    url = database_url({"H5_DATABASE_URL": override}) if override else database_url()
    schema = f"h5_test_{uuid4().hex}"
    manager = build_engine(url)
    with manager.begin() as connection:
        connection.execute(CreateSchema(schema))
    isolated = build_engine(
        url.update_query_dict({"options": f"-csearch_path={schema} -clock_timeout=3000"})
    )
    try:
        with isolated.connect() as connection:
            assert connection.scalar(text("SELECT current_schema()")) == schema
            assert connection.scalar(text("SELECT current_schemas(false)")) == [schema]
        yield isolated
    finally:
        isolated.dispose()
        with manager.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        manager.dispose()


def migrate(engine: Engine, target: str = "head", *, down: bool = False) -> None:
    cfg = Config(str(BACKEND / "alembic.ini"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        if down:
            command.downgrade(cfg, target)
        else:
            command.upgrade(cfg, target)


@pytest.fixture
def engine(empty_engine):
    migrate(empty_engine)
    return empty_engine


@pytest.fixture
def sessions(engine):
    return session_factory(engine)


@pytest.fixture
def ideas(sessions):
    import hashlib

    from app.db.models import Idea

    with sessions.begin() as session:
        items = [
            Idea(
                title=title,
                description=title,
                fingerprint=hashlib.sha256(title.encode()).hexdigest(),
            )
            for title in ("流浪猫收容所", "黑洞吞噬")
        ]
        session.add_all(items)
        session.flush()
        return [item.id for item in items]
