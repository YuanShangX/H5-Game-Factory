"""FastAPI startup, configuration, readiness and stable sanitised errors."""

import json
import logging
import re
from logging import LogRecord

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import URL, create_engine, text

from app.config import Settings, get_settings
from app.health import inspect_readiness
from app.logging_setup import JsonLogFormatter, request_id_var
from app.main import create_app


def test_development_health_routes_and_verified_revision(engine):
    app = create_app(settings=Settings(_env_file=None, db_password="test-only"), engine=engine)
    with TestClient(app) as client:
        live = client.get("/health/live", headers={"x-request-id": "forged"})
        assert live.status_code == 200 and live.json() == {"status": "live"}
        generated = live.headers["x-request-id"]
        assert re.fullmatch(r"[a-f0-9]{32}", generated) and generated != "forged"
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ready",
            "database": {"status": "ready", "migration": "0004"},
        }


def test_health_and_sanitised_errors_before_database_configured():
    app = create_app(settings=Settings(_env_file=None))
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["code"] == "database_unavailable"
        assert "request_id" in error and "password" not in response.text.lower()
        missing = client.get("/this-route-does-not-exist")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "http_404"
        assert "Starlette" not in missing.text


def test_invalid_database_url_does_not_break_liveness():
    settings = Settings(
        _env_file=None,
        database_url_override=SecretStr("not a valid SQLAlchemy URL"),
    )
    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"
    assert "SQLAlchemy" not in response.text


def test_unreachable_database_is_reported_without_connection_details():
    engine = create_engine(
        URL.create(
            "postgresql+psycopg",
            username="test-user",
            password="sensitive-test-password",
            host="127.0.0.1",
            port=1,
            database="not-used",
        ),
        connect_args={"connect_timeout": 1},
    )
    try:
        with TestClient(create_app(settings=Settings(_env_file=None), engine=engine)) as client:
            response = client.get("/health/ready")
    finally:
        engine.dispose()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"
    assert "sensitive-test-password" not in response.text
    assert "postgresql" not in response.text


def test_unhandled_error_response_is_sanitised_and_traced():
    app = create_app(settings=Settings(_env_file=None))

    def explode():
        raise RuntimeError("sensitive database credential")

    app.add_api_route("/explode", explode)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/explode")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "sensitive database credential" not in response.text
    assert response.headers["x-request-id"] == response.json()["error"]["request_id"]


def test_validation_error_response_never_reflects_invalid_input():
    app = create_app(settings=Settings(_env_file=None))

    @app.get("/items/{item_id}")
    def read_item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    with TestClient(app) as client:
        response = client.get("/items/private-token-value")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "private-token-value" not in response.text
    assert "input" not in response.json()["error"]["details"]["fields"][0]
    assert response.headers["x-request-id"] == response.json()["error"]["request_id"]


def test_live_even_when_database_is_not_ready(engine):
    broken = engine.execution_options(isolation_level="AUTOCOMMIT")
    with broken.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version CASCADE"))
    app = create_app(settings=Settings(_env_file=None), engine=broken)
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        ready = client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json()["error"]["code"] == "database_not_ready"


def test_database_config_environment_aliases_and_password_redaction(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("H5_DB_HOST", "db.internal.example")
    monkeypatch.setenv("H5_DB_PORT", "6543")
    monkeypatch.setenv("H5_SERVER_HOST", "127.0.0.2")
    monkeypatch.setenv("H5_SERVER_PORT", "8765")
    monkeypatch.setenv("H5_DB_NAME", "a safe test database")
    monkeypatch.setenv("H5_DB_USER", "test user")
    monkeypatch.setenv("H5_DB_PASSWORD", "@/#:p% +中文")
    settings = get_settings()
    url = settings.sqlalchemy_url
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "@/#:p% +中文"
    assert settings.server_host == "127.0.0.2" and settings.server_port == 8765
    assert url.render_as_string(hide_password=True).startswith("postgresql+psycopg://")
    assert "@/#" not in str(settings) and "@/#" not in url.render_as_string(hide_password=True)
    monkeypatch.setenv("H5_DB_PORT", "not-a-port")
    get_settings.cache_clear()
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    assert "@/#:p%" not in str(error.value)
    get_settings.cache_clear()


def test_safe_structured_logging_propagates_request_id():
    token = request_id_var.set("f" * 32)
    try:
        record = LogRecord("app.test", logging.INFO, __file__, 1, "ready", (), None)
        payload = json.loads(JsonLogFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert payload["request_id"] == "f" * 32
    assert set(payload) == {"timestamp", "level", "logger", "message", "request_id"}


def test_structured_logs_include_only_allowlisted_request_metadata():
    record = LogRecord("app.http", logging.INFO, __file__, 1, "request completed", (), None)
    record.status_code = 503
    record.method = "GET"
    record.path = "/health/ready"
    record.password = "must-not-be-logged"

    payload = json.loads(JsonLogFormatter().format(record))

    assert payload["status_code"] == 503
    assert payload["method"] == "GET"
    assert payload["path"] == "/health/ready"
    assert "password" not in payload


def test_invalid_database_urls_are_rejected():
    settings = Settings(_env_file=None, database_url_override=SecretStr("sqlite:///unsafe.db"))
    with pytest.raises(ValueError, match="PostgreSQL"):
        _ = settings.sqlalchemy_url
    with pytest.raises(ValidationError):
        Settings(_env_file=None, db_port=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, server_host="   ")


def test_missing_table_is_safely_reported_without_revealing_dsn(empty_engine):
    from app.errors import AppError

    with pytest.raises(AppError) as error:
        inspect_readiness(empty_engine)
    assert error.value.code == "database_not_ready"
    assert error.value.details["missing_tables"]
    assert "password" not in error.value.message.lower()


def test_missing_migration_files_are_reported_as_not_ready(monkeypatch, empty_engine):
    from app.errors import AppError

    def missing_migration_head():
        raise RuntimeError("private filesystem detail")

    monkeypatch.setattr("app.health.expected_migration", missing_migration_head)
    with pytest.raises(AppError) as error:
        inspect_readiness(empty_engine)

    assert error.value.code == "database_not_ready"
    assert "private filesystem detail" not in error.value.message
