from io import StringIO
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.db.connection import BACKEND, database_url
from app.db.models import Base

from .conftest import migrate


def test_configuration():
    secret = "p@ss/#%= +中文"
    url = database_url({"H5_DB_PASSWORD": secret})
    assert url.drivername == "postgresql+psycopg"
    assert url.password == secret and secret not in str(url)
    assert database_url({"H5_DATABASE_URL": "postgresql://example/db"}).database == "db"
    with pytest.raises(ValueError):
        database_url({"H5_DATABASE_URL": "sqlite:///tmp.sqlite"})
    with pytest.raises(ValueError):
        database_url({})


@pytest.mark.parametrize("revision", ["0003", "0004"])
def test_offline_script_runs_as_plain_sql(empty_engine, revision):
    script = StringIO()
    config = Config(str(BACKEND / "alembic.ini"), output_buffer=script)
    command.upgrade(config, revision, sql=True)
    snapshot = (BACKEND / "sql" / f"{revision}_schema.sql").read_text(encoding="utf-8")
    assert snapshot == script.getvalue()
    # Execute without driver substitutions, exactly as a plain SQL client would.
    with empty_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        db = connection.connection.driver_connection
        db.execute(snapshot)
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
        assert db.execute("SELECT count(*) FROM passed_tests").fetchone() == (0,)


def test_upgrade_with_data_and_rebuild(empty_engine):
    engine = empty_engine
    migrate(engine, "0001")
    with engine.begin() as conn:
        idea_id = conn.scalar(
            text("""
            INSERT INTO ideas (title, description, fingerprint)
            VALUES ('保留','测试已有记录', repeat('a',64)) RETURNING id
        """)
        )
        batch_id, game_id, task_id = uuid4(), uuid4(), uuid4()
        conn.execute(
            text("INSERT INTO batches (id, request_hash) VALUES (:id, repeat('b',64))"),
            {"id": batch_id},
        )
        conn.execute(
            text("INSERT INTO games (id, idea_id, title) VALUES (:id,:idea,'保留')"),
            {"id": game_id, "idea": idea_id},
        )
        refs = {"task": task_id, "game": game_id, "batch": batch_id}
        conn.execute(
            text("INSERT INTO tasks (id,batch_id,game_id) VALUES (:task,:batch,:game)"), refs
        )
        conn.execute(
            text("""
            INSERT INTO requirements (task_id,game_id,req_no,user_text)
            VALUES (:task,:game,1,'原始需求')
        """),
            refs,
        )
    migrate(engine, "0002")
    with engine.begin() as conn:
        asset_id = conn.scalar(
            text("""
            INSERT INTO assets(path,digest,source,usage_terms)
            VALUES ('assets/cat',repeat('c',64),'generated','pending') RETURNING id
        """)
        )
    migrate(engine)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT user_text FROM requirements")) == "原始需求"
        assert conn.scalar(text("SELECT id FROM assets")) == asset_id
        assert conn.scalar(text("SELECT id FROM tasks")) == task_id
        assert conn.scalar(text("SELECT id FROM ideas")) == idea_id
        assert conn.scalar(text("SELECT count(*) FROM passed_tests")) == 0
    migrate(engine, "0001", down=True)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT user_text FROM requirements")) == "原始需求"
    migrate(engine, "base", down=True)
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    assert not inspect(engine).get_enums()
    assert not inspect(engine).get_domains()
    migrate(engine)
    migrate(engine)
    assert len(Base.metadata.tables) == 20
    assert set(inspect(engine).get_table_names()) == {*Base.metadata.tables, "alembic_version"}
    assert inspect(engine).get_view_names() == ["passed_tests"]
    with engine.begin() as conn:
        cfg = Config(str(BACKEND / "alembic.ini"))
        cfg.attributes["connection"] = conn
        command.check(cfg)


def test_domain_stage_and_batch_checks(engine):
    statements = [
        "INSERT INTO ideas(title,description,fingerprint) VALUES ('a','x','not-digest')",
        "INSERT INTO ideas(title,description,fingerprint) VALUES ('a',' ',repeat('a',64))",
        "INSERT INTO batches(id,request_hash,mode) VALUES (gen_random_uuid(),repeat('a',64),'staged')",
        "INSERT INTO batches(id,request_hash,budget) VALUES (gen_random_uuid(),repeat('a',64),10)",
        """INSERT INTO batches(id,request_hash,mode,gates)
           VALUES (gen_random_uuid(),repeat('a',64),'staged','{package}')""",
    ]
    for statement in statements:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.exec_driver_sql(statement)
