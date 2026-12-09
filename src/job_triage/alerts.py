"""Alerts for the user: the worker raises them, the bot sends them (`docs/design.md`)."""

from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from job_triage.db.tables import AlertRow

log = structlog.get_logger(__name__)

# The same alert (same key) is raised at most once per this window.
REPEAT_AFTER = timedelta(hours=24)


def raise_alert(session: Session, key: str, text: str) -> bool:
    """Queue an alert unless one with this key was raised recently. Returns True if queued."""
    since = datetime.now(UTC) - REPEAT_AFTER
    recent = session.scalar(
        select(AlertRow.id).where(AlertRow.key == key, AlertRow.created_at >= since).limit(1)
    )
    if recent is not None:
        return False
    session.add(AlertRow(key=key, text=text))
    session.commit()
    log.warning("alert_raised", key=key, text=text)
    return True


def unsent_alerts(session: Session) -> list[AlertRow]:
    return list(
        session.scalars(select(AlertRow).where(AlertRow.sent_at.is_(None)).order_by(AlertRow.id))
    )


def mark_alert_sent(session: Session, alert_id: int) -> None:
    session.execute(
        update(AlertRow).where(AlertRow.id == alert_id).values(sent_at=datetime.now(UTC))
    )
    session.commit()
