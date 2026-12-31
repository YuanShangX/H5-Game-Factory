"""Database configuration. Importing this module does not open a connection."""

import os
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import URL, Engine, create_engine, make_url
from sqlalchemy.orm import Session, sessionmaker

BACKEND = Path(__file__).resolve().parents[2]


def database_url(settings: Mapping[str, str] | None = None) -> URL:
    if settings is None:
        values = dotenv_values(BACKEND / ".env", interpolate=False)
        settings = {key: value for key, value in values.items() if value is not None} | os.environ

    if raw := settings.get("H5_DATABASE_URL"):
        url = make_url(raw)
        if url.drivername not in {"postgresql", "postgresql+psycopg"} or not url.database:
            raise ValueError("H5_DATABASE_URL 需要指定 PostgreSQL 数据库")
        return url.set(drivername="postgresql+psycopg")

    if not (password := settings.get("H5_DB_PASSWORD")):
        raise ValueError("请在环境变量或 backend/.env 中设置 H5_DB_PASSWORD 或 H5_DATABASE_URL")
    return URL.create(
        drivername="postgresql+psycopg",
        host=settings.get("H5_DB_HOST", "127.0.0.1"),
        port=int(settings.get("H5_DB_PORT", "5432")),
        database=settings.get("H5_DB_NAME", "h5_game_factory"),
        username=settings.get("H5_DB_USER", "h5_game_factory"),
        password=password,
    )


def build_engine(url: URL | None = None) -> Engine:
    return create_engine(
        url if url is not None else database_url(),
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"connect_timeout": 10},
    )


def session_factory(engine: Engine) -> sessionmaker[Session]:
    """Call factory.begin() once per short business transaction."""
    return sessionmaker(engine, expire_on_commit=False)
