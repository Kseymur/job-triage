"""Reads and writes on `applications` for pipeline applications (one per job)."""

from datetime import date

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from job_triage.db.tables import ApplicationRow
from job_triage.models import Job, LetterDraft


def save_draft(session: Session, job: Job, draft: LetterDraft) -> None:
    """Create the job's application with this draft, or replace the draft of the existing
    one (a rerun or a regeneration): never a second row for the same job. A new draft
    clears their earlier edit and makes the bot send a fresh review card. Commits."""
    letter = {
        "letter": draft.letter.model_dump(mode="json"),
        "letter_draft": draft.text,
        "letter_final": None,
        "review_reason": " | ".join(draft.problems) or None,
        "review_card_sent_at": None,
    }
    stmt = insert(ApplicationRow).values(
        job_id=job.id,
        source="pipeline",
        company=job.company,
        company_norm=job.company_norm,
        title=job.title,
        **letter,
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["job_id"], index_where=text("job_id IS NOT NULL"), set_=letter
        )
    )
    session.commit()


def get_application(session: Session, job_id: str) -> ApplicationRow | None:
    return session.scalars(select(ApplicationRow).where(ApplicationRow.job_id == job_id)).first()


def set_final(session: Session, job_id: str, letter_text: str) -> None:
    """The user's corrected letter."""
    session.execute(
        update(ApplicationRow)
        .where(ApplicationRow.job_id == job_id)
        .values(letter_final=letter_text)
    )
    session.commit()


def mark_sent(session: Session, job_id: str, on: date) -> None:
    """They applied: the final letter is their edit, or the draft when they changed nothing."""
    session.execute(
        update(ApplicationRow)
        .where(ApplicationRow.job_id == job_id)
        .values(
            applied_on=on,
            letter_final=func.coalesce(ApplicationRow.letter_final, ApplicationRow.letter_draft),
        )
    )
    session.commit()


def use_regeneration(session: Session, job_id: str, limit: int) -> bool:
    """Count one regeneration if the job has any left. False when the limit is reached."""
    used = session.execute(
        update(ApplicationRow)
        .where(ApplicationRow.job_id == job_id, ApplicationRow.regenerations < limit)
        .values(regenerations=ApplicationRow.regenerations + 1)
    )
    session.commit()
    return bool(used.rowcount)  # type: ignore[attr-defined]
