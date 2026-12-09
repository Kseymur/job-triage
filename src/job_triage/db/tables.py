"""SQLAlchemy tables. Change them together with an Alembic migration
(`uv run alembic revision --autogenerate -m "..."`, then review the generated file).

Enum-like columns (`state`, `source`, `label`, ...) are plain strings validated by the
Pydantic models in `models.py`, so adding a state needs no enum migration.
LangGraph's checkpointer creates its own tables; they are not declared here.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from job_triage.models import JobState, SourceItemStatus

# JSONB on Postgres, plain JSON elsewhere.
JsonDict = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JsonDict,
    }


class JobRow(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    company: Mapped[str | None] = mapped_column(Text)
    company_norm: Mapped[str | None] = mapped_column(Text, index=True)
    description: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(8))
    apply_channel: Mapped[str] = mapped_column(String(32))
    apply_target: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None]
    fetched_at: Mapped[datetime]
    dedupe_key: Mapped[str] = mapped_column(Text, unique=True)
    source_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_items.id", ondelete="SET NULL", name="fk_jobs_source_item_id"),
        index=True,
        comment="The raw post this job was extracted from (Telegram).",
    )
    details_url: Mapped[str | None] = mapped_column(
        Text, comment="The vacancy's own page, when the post links one."
    )
    page_text: Mapped[str | None] = mapped_column(
        Text, comment="Main text of the page at details_url (untrusted)."
    )
    page_status: Mapped[str | None] = mapped_column(
        String(16), comment="ok / empty / blocked / denied / failed; NULL = not fetched."
    )
    page_fetched_at: Mapped[datetime | None]

    state: Mapped[str] = mapped_column(String(32), default=JobState.NEW, index=True)
    gate_result: Mapped[dict[str, Any] | None] = mapped_column(
        comment="GateResult as JSON, set by the gate node."
    )
    card_sent_at: Mapped[datetime | None] = mapped_column(
        comment="When the bot sent the digest card; NULL = not sent yet."
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class SourceItemRow(Base):
    """Raw items (Telegram posts) before the extract node turns them into jobs."""

    __tablename__ = "source_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    feed: Mapped[str] = mapped_column(String(128))
    seq: Mapped[int] = mapped_column(BigInteger)
    external_id: Mapped[str] = mapped_column(String(256))
    url: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime]
    fetched_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(32), default=SourceItemStatus.NEW, index=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    # The cursor query: max(seq) per (source, feed).
    __table_args__ = (
        UniqueConstraint("source", "external_id"),
        Index("ix_source_items_source_feed_seq", "source", "feed", "seq"),
    )


class ApplicationRow(Base):
    __tablename__ = "applications"
    __table_args__ = (
        # One application per job; manual imports have no job, so the index skips NULLs.
        Index(
            "uq_applications_job_id",
            "job_id",
            unique=True,
            postgresql_where="job_id IS NOT NULL",
        ),
        # Seed-import idempotency key. NULLS NOT DISTINCT: rows without a title still clash.
        Index(
            "uq_applications_manual_key",
            "applied_on",
            "company_norm",
            "title",
            unique=True,
            postgresql_where="source = 'manual'",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(16))
    company: Mapped[str | None] = mapped_column(Text)
    company_norm: Mapped[str | None] = mapped_column(Text, index=True)
    title: Mapped[str | None] = mapped_column(Text)
    applied_on: Mapped[date | None] = mapped_column(Date)
    outcome: Mapped[str | None] = mapped_column(String(16))
    raw: Mapped[dict[str, Any] | None] = mapped_column(
        comment="Original seed row for manual imports."
    )
    letter: Mapped[dict[str, Any] | None] = mapped_column(
        comment="CoverLetter as JSON: paragraphs with their fact ids."
    )
    letter_draft: Mapped[str | None] = mapped_column(Text, comment="Letter text shown to them.")
    letter_final: Mapped[str | None] = mapped_column(
        Text, comment="Text after their edits; equals the draft when sent unchanged."
    )
    review_reason: Mapped[str | None] = mapped_column(
        Text, comment="Why the letter needs their attention, e.g. a failed check."
    )
    regenerations: Mapped[int] = mapped_column(
        default=0, server_default="0", comment="Regenerate presses used."
    )
    review_card_sent_at: Mapped[datetime | None] = mapped_column(
        comment="When the bot sent the review card; NULL = not sent yet."
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ReviewRow(Base):
    """A decision or label from the user in Telegram: digest labels, review decisions."""

    __tablename__ = "reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32), comment="e.g. 'digest_label'.")
    label: Mapped[str] = mapped_column(String(16), comment="apply / skip / not_sure.")
    payload: Mapped[dict[str, Any] | None] = mapped_column(
        comment="Extra data: the gate decision at label time; regenerations used at a review."
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AlertRow(Base):
    """A problem for the user (source broken, budget reached). The worker writes, the bot sends."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), index=True, comment="Dedupe key, e.g. 'budget'.")
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)
    sent_at: Mapped[datetime | None]


class LlmCallRow(Base):
    """One model call through `llm/gateway.py`; the budget guard sums `cost_usd`."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    node: Mapped[str] = mapped_column(String(32))
    prompt_version: Mapped[str] = mapped_column(String(32), default="", server_default="")
    model: Mapped[str] = mapped_column(String(128))
    prompt_tokens: Mapped[int] = mapped_column(default=0)
    completion_tokens: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
    latency_ms: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)
