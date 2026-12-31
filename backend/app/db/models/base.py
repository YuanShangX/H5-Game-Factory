"""PostgreSQL types used by all mapped tables."""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from sqlalchemy import DateTime, Text, text
from sqlalchemy.dialects.postgresql import DOMAIN, ENUM, JSONB
from sqlalchemy.orm import DeclarativeBase, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {
        str: Text,
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
    }


class TextDomain(DOMAIN):
    """SQLAlchemy 2.1 needs the operator family of the underlying PostgreSQL type."""

    operator_classes = Text.operator_classes


STAGES = ("evaluate", "plan", "assets", "develop", "test", "judge", "package", "verify")
TASK_STAGE = ENUM(*STAGES, name="task_stage", metadata=Base.metadata)
SHA256_HEX = TextDomain(
    "sha256_hex", Text(), check="VALUE ~ '^[0-9a-f]{64}$'", metadata=Base.metadata
)
GeneratedId = Annotated[
    UUID, mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
]
CreatedAt = Annotated[datetime, mapped_column(server_default=text("now()"))]
Digest = Annotated[str, mapped_column(SHA256_HEX)]
JsonObject = Annotated[dict[str, Any], mapped_column(JSONB, server_default="{}")]
JsonList = Annotated[list[Any], mapped_column(JSONB, server_default="[]")]
