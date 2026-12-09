"""Reads and writes on the `source_items` table (raw posts before extraction)."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from job_triage.db.tables import SourceItemRow
from job_triage.models import SourceItem, SourceItemStatus


def store_new_items(session: Session, items: Sequence[SourceItem]) -> int:
    """Insert items, skipping ones already stored (same source + external_id).
    Returns the number inserted. Commits."""
    if not items:
        return 0
    stmt = (
        insert(SourceItemRow)
        .values([i.model_dump() for i in items])
        .on_conflict_do_nothing(index_elements=["source", "external_id"])
        .returning(SourceItemRow.id)
    )
    inserted = len(session.execute(stmt).all())
    session.commit()
    return inserted


def max_seq_by_feed(session: Session, source: str) -> dict[str, int]:
    """The highest stored `seq` per feed: where the next read of each feed starts."""
    rows = session.execute(
        select(SourceItemRow.feed, func.max(SourceItemRow.seq))
        .where(SourceItemRow.source == source)
        .group_by(SourceItemRow.feed)
    )
    return {feed: seq for feed, seq in rows}


def new_items(session: Session, limit: int) -> list[tuple[int, SourceItem]]:
    """Items waiting for extraction, freshest first (stale posts matter least)."""
    rows = session.scalars(
        select(SourceItemRow)
        .where(SourceItemRow.status == SourceItemStatus.NEW)
        .order_by(SourceItemRow.published_at.desc())
        .limit(limit)
    )
    return [(r.id, SourceItem.model_validate(r, from_attributes=True)) for r in rows]


def set_status(session: Session, item_id: int, status: SourceItemStatus) -> None:
    session.execute(update(SourceItemRow).where(SourceItemRow.id == item_id).values(status=status))
    session.commit()


def latest_fetched_at(session: Session, source: str) -> datetime | None:
    """When the newest stored item of a source was fetched (None: nothing stored yet)."""
    return session.scalar(
        select(func.max(SourceItemRow.fetched_at)).where(SourceItemRow.source == source)
    )
