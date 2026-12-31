"""Validated runtime settings with one source of truth for app and database config."""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url

from app.db.connection import BACKEND


def local_provider(url: str) -> bool:
    return urlsplit(url).hostname in {"127.0.0.1", "::1", "localhost"}


def provider_url(value: str) -> str:
    """Normalise a provider root identically for environment, editor and outgoing requests."""
    value = value.strip().rstrip("/")
    if not value:
        return ""
    parsed = urlsplit(value)
    if (
        len(value) > 2048
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port == 0
        or parsed.netloc.endswith(":")
        or "%" in parsed.netloc
        or any(c in value for c in "?#")
        or any(
            c.isspace() or not c.isprintable() or c in '\\{}[]"' for c in value.replace("[::1]", "")
        )
        or any(part in {".", ".."} for part in unquote(parsed.path).split("/"))
        or (parsed.scheme != "https" and not (local_provider(value) and parsed.scheme == "http"))
    ):
        raise ValueError("模型地址必须使用 HTTPS 或本机 HTTP，且不能包含凭证或查询参数")
    return value


class Settings(BaseSettings):
    """Load environment variables first and non-secret local defaults second."""

    model_config = SettingsConfigDict(
        env_file=BACKEND / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        populate_by_name=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = Field(
        default="H5 Game Factory 2.0", validation_alias="H5_APP_NAME", min_length=1, max_length=100
    )
    app_environment: Literal["development", "testing", "production"] = Field(
        default="development", validation_alias="H5_APP_ENV"
    )
    server_host: str = Field(default="127.0.0.1", validation_alias="H5_SERVER_HOST", min_length=1)
    server_port: int = Field(default=8000, validation_alias="H5_SERVER_PORT", ge=1, le=65535)
    log_level: Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"] = Field(
        default="INFO", validation_alias="H5_LOG_LEVEL"
    )
    db_host: str = Field(default="127.0.0.1", validation_alias="H5_DB_HOST", min_length=1)
    db_port: int = Field(default=5432, validation_alias="H5_DB_PORT", ge=1, le=65535)
    db_name: str = Field(default="h5_game_factory", validation_alias="H5_DB_NAME", min_length=1)
    db_user: str = Field(default="h5_game_factory", validation_alias="H5_DB_USER", min_length=1)
    db_password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("H5_DB_PASSWORD", "db_password"),
    )
    database_url_override: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("H5_DATABASE_URL", "database_url_override"),
    )
    llm_model: str = Field(default="", validation_alias="LLM_MODEL")
    price_currency: str | None = Field(default=None, validation_alias="H5_PRICE_CURRENCY")
    input_per_million: Decimal | None = Field(
        default=None, ge=0, validation_alias="H5_INPUT_PER_MILLION"
    )
    output_per_million: Decimal | None = Field(
        default=None, ge=0, validation_alias="H5_OUTPUT_PER_MILLION"
    )
    data_root: Path = Field(default=BACKEND.parent / "data", validation_alias="H5_DATA_ROOT")
    step_timeout: int = Field(default=900, validation_alias="H5_STEP_TIMEOUT", ge=5, le=7200)
    worker_count: int = Field(default=2, validation_alias="H5_WORKERS", ge=1, le=12)
    receipt_poll_seconds: int = Field(
        default=60, validation_alias="H5_RECEIPT_POLL_SECONDS", ge=10, le=86400
    )
    llm_receipt_path: str = Field(
        default="",
        validation_alias="H5_LLM_RECEIPT_PATH",
        max_length=160,
        pattern=r"^([A-Za-z0-9_-]+/)*$",
    )
    image_receipt_path: str = Field(
        default="",
        validation_alias="H5_IMAGE_RECEIPT_PATH",
        max_length=160,
        pattern=r"^([A-Za-z0-9_-]+/)*$",
    )
    default_budget: Decimal | None = Field(
        default=None, validation_alias="H5_DEFAULT_BUDGET", ge=0, max_digits=18, decimal_places=6
    )
    default_unit: str = Field(
        default="TOK", validation_alias="H5_DEFAULT_UNIT", pattern=r"^[A-Z]{3}$"
    )
    source_limit: int = Field(
        default=2_000_000, validation_alias="H5_SOURCE_BYTES", ge=4096, le=10_000_000
    )

    @field_validator("data_root")
    @classmethod
    def absolute_root(cls, root: Path) -> Path:
        return (BACKEND / root.expanduser()).resolve()

    llm_vision_model: str = Field(default="", validation_alias="LLM_VISION_MODEL")
    image_base_url: str = Field(default="", validation_alias="H5_IMAGE_BASE_URL", repr=False)
    image_model: str = Field(default="", validation_alias="H5_IMAGE_MODEL")
    image_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="H5_IMAGE_API_KEY")
    image_transport: Literal["httpx", "curl"] | None = Field(
        default=None, validation_alias="H5_IMAGE_TRANSPORT"
    )
    image_cost: Decimal | None = Field(
        default=None, ge=0, decimal_places=6, validation_alias="H5_IMAGE_COST"
    )
    image_unit: str = Field(default="TOK", pattern=r"^[A-Z]{3}$", validation_alias="H5_IMAGE_UNIT")
    image_usage_terms: str = Field(default="", validation_alias="H5_IMAGE_USAGE_TERMS")
    llm_base_url: str = Field(default="", validation_alias="LLM_BASE_URL", repr=False)
    llm_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="LLM_API_KEY")
    llm_timeout: float = Field(default=180, validation_alias="LLM_TIMEOUT", gt=0, le=1800)
    llm_transport: Literal["httpx", "curl"] = Field(
        default="httpx", validation_alias="LLM_TRANSPORT"
    )
    llm_response_format: Literal["json_schema", "json_object"] = Field(
        default="json_schema", validation_alias="LLM_RESPONSE_FORMAT"
    )

    @field_validator("llm_base_url", "image_base_url")
    @classmethod
    def safe_endpoint(cls, value: str) -> str:
        return provider_url(value)

    @property
    def image_configured(self) -> bool:
        return bool(
            self.image_base_url
            and self.image_model.strip()
            and self.image_api_key.get_secret_value().strip()
            and self.image_usage_terms.strip()
            and self.image_cost is not None
        )

    @property
    def model_configured(self) -> bool:
        return bool(
            self.llm_api_key.get_secret_value().strip()
            and self.llm_model.strip()
            and self.llm_base_url
        )

    @field_validator("app_name", "server_host", "db_host", "db_name", "db_user", mode="before")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def uppercase_log_level(cls, value: str) -> str:
        return value.strip().upper() if isinstance(value, str) else value

    @property
    def sqlalchemy_url(self) -> URL:
        if value := self.database_url_override.get_secret_value().strip():
            url = make_url(value)
            if url.drivername not in {"postgresql", "postgresql+psycopg"} or not url.database:
                raise ValueError("H5_DATABASE_URL 必须是包含数据库名的 PostgreSQL 连接")
            return url.set(drivername="postgresql+psycopg")
        password = self.db_password.get_secret_value()
        if not password:
            raise ValueError("请在环境变量或 backend/.env 中设置 H5_DB_PASSWORD")
        return URL.create(
            "postgresql+psycopg",
            username=self.db_user,
            password=password,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cache stable per-process configuration. Tests inject explicit settings."""
    return Settings()
