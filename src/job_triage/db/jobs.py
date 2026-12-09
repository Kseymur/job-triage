"""Reads and writes on the `jobs` table used by ingestion."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from job_triage.db.tables import JobRow
from job_triage.models import Job, JobState, PageResult


def store_new_jobs(session: Session, jobs: Sequence[Job]) -> list[str]:
    """Insert jobs with state NEW; a job whose id or dedupe_key is already stored is
    skipped. Returns the ids actually inserted. Commits."""
    if not jobs:
        return []
    stmt = (
        insert(JobRow)
        .values([{**j.model_dump(), "state": JobState.NEW} for j in jobs])
        .on_conflict_do_nothing()  # any unique key: id or dedupe_key
        .returning(JobRow.id)
    )
    ids = list(session.scalars(stmt))
    session.commit()
    return ids


def set_state(
    session: Session, job_id: str, state: JobState, gate_result: dict[str, Any] | None = None
) -> None:
    values: dict[str, Any] = {"state": state}
    if gate_result is not None:
        values["gate_result"] = gate_result
    session.execute(update(JobRow).where(JobRow.id == job_id).values(**values))
    session.commit()


def set_page(session: Session, job_id: str, result: PageResult, fetched_at: datetime) -> None:
    session.execute(
        update(JobRow)
        .where(JobRow.id == job_id)
        .values(page_text=result.text, page_status=result.status, page_fetched_at=fetched_at)
    )
    session.commit()


def jobs_to_run(session: Session, limit: int) -> list[JobRow]:
    """Jobs the graph has not finished: NEW (never run) and GATE (gate pending, e.g. after
    a budget pause or an error). Freshest first. ASK_GATE jobs wait for the user instead."""
    return list(
        session.scalars(
            select(JobRow)
            .where(JobRow.state.in_([JobState.NEW, JobState.GATE]))
            .order_by(JobRow.published_at.desc().nulls_last())
            .limit(limit)
        )
    )


def jobs_to_draft(session: Session, limit: int) -> list[JobRow]:
    """Jobs the user pressed Apply on that have no letter yet. Oldest press first."""
    return list(
        session.scalars(
            select(JobRow)
            .where(JobRow.state == JobState.TO_DRAFT)
            .order_by(JobRow.updated_at.asc())
            .limit(limit)
        )
    )
