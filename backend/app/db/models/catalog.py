"""Creative ideas, provenance, batches and persistent game identities."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, Index, Numeric, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from .base import TASK_STAGE, Base, CreatedAt, Digest, GeneratedId, JsonObject


class Idea(Base):
    __tablename__ = "ideas"
    __table_args__ = (
        CheckConstraint("btrim(description) <> ''"),
        Index("ideas_by_tag", "tags", postgresql_using="gin"),
    )

    id: Mapped[GeneratedId]
    title: Mapped[str]
    description: Mapped[str]
    fingerprint: Mapped[Digest] = mapped_column(unique=True)
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    created_at: Mapped[CreatedAt]


class IdeaSource(Base):
    __tablename__ = "idea_sources"
    __table_args__ = (
        CheckConstraint("source_kind IN ('csv','json','manual','ai')"),
        CheckConstraint("prior_uses >= 0"),
        Index("sources_by_idea", "idea_id"),
    )

    source_key: Mapped[str] = mapped_column(primary_key=True)
    source_kind: Mapped[str]
    origin: Mapped[JsonObject]
    source_no: Mapped[str] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(ForeignKey("ideas.id"))
    raw_description: Mapped[str]
    prior_uses: Mapped[int] = mapped_column(server_default="0")
    imported_at: Mapped[CreatedAt]


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (
        CheckConstraint("mode IN ('interactive','automatic','staged')"),
        CheckConstraint("selection_limit > 0"),
        CheckConstraint("budget >= 0"),
        CheckConstraint("budget IS NULL OR currency IS NOT NULL"),
        CheckConstraint("(mode = 'staged') = (cardinality(gates) > 0)"),
        CheckConstraint("gates <@ ARRAY['plan','test','judge']::task_stage[]"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    request_hash: Mapped[Digest]
    mode: Mapped[str] = mapped_column(server_default="interactive")
    gates: Mapped[list[str]] = mapped_column(ARRAY(TASK_STAGE), server_default="{}")
    selection_limit: Mapped[int | None]
    budget: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    currency: Mapped[str | None]
    created_at: Mapped[CreatedAt]


class Game(Base):
    __tablename__ = "games"
    __table_args__ = (
        Index("games_by_idea", "idea_id"),
        ForeignKeyConstraint(
            ["id", "playable_build_id"],
            ["builds.game_id", "builds.id"],
            name="fk_game_playable",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["id", "accepted_build_id"],
            ["releases.game_id", "releases.build_id"],
            name="fk_game_accepted",
            use_alter=True,
        ),
    )

    id: Mapped[GeneratedId]
    idea_id: Mapped[UUID] = mapped_column(ForeignKey("ideas.id"))
    title: Mapped[str]
    playable_build_id: Mapped[UUID | None]
    accepted_build_id: Mapped[UUID | None]
    created_at: Mapped[CreatedAt]
