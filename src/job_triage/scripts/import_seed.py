"""Import the manual application log into `applications`.

    uv run python -m job_triage.scripts.import_seed [path/to/manual_applications.csv]

Idempotent: rows are keyed by (applied_on, company_norm, title), so rerunning imports
only rows that are not in the database yet.
"""

import csv
import sys
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, field_validator
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from job_triage.db import get_sessionmaker
from job_triage.db.tables import ApplicationRow
from job_triage.models import Application
from job_triage.normalize import company_norm

DEFAULT_PATH = Path("data/seed/manual_applications.csv")

type ApplyMethod = Literal[
    "cover_letter",
    "questionnaire",
    "easy_apply",
    "ats_apply",
    "email",
    "recruiter_dm",
    "recruiter_inbound",
]


class SeedRow(BaseModel):
    """One CSV row; validation catches typos in the hand-written log."""

    applied_on: date
    company: str
    title: str | None
    platform: str  # where they applied: hh, linkedin, a company site, ...
    apply_method: list[ApplyMethod]
    apply_target: str | None
    outcome: Literal["rejected", "no_reply"]
    notes: str | None

    @field_validator("title", "apply_target", "notes", mode="before")
    @classmethod
    def _empty_to_none(cls, v: str | None) -> str | None:
        return v.strip() or None if isinstance(v, str) else v

    @field_validator("apply_method", mode="before")
    @classmethod
    def _split_methods(cls, v: str | list[str]) -> list[str]:
        return [m.strip() for m in v.split(";") if m.strip()] if isinstance(v, str) else v


def read_seed(path: Path) -> list[Application]:
    with path.open(encoding="utf-8", newline="") as f:
        raw_rows = list(csv.DictReader(f))
    apps = []
    for raw in raw_rows:
        row = SeedRow.model_validate(raw)
        apps.append(
            Application(
                source="manual",
                job_id=None,
                company=row.company,
                company_norm=company_norm(row.company),
                title=row.title,
                applied_on=row.applied_on,
                outcome=row.outcome,
                raw=raw,
            )
        )
    return apps


def import_seed(session: Session, apps: list[Application]) -> int:
    """Insert applications, skipping ones already present. Returns the number inserted."""
    if not apps:
        return 0
    stmt = (
        insert(ApplicationRow)
        .values([a.model_dump() for a in apps])
        # Matches the partial unique index uq_applications_manual_key.
        .on_conflict_do_nothing(
            index_elements=["applied_on", "company_norm", "title"],
            index_where=text("source = 'manual'"),
        )
        .returning(ApplicationRow.id)
    )
    inserted = len(session.execute(stmt).all())
    session.commit()
    return inserted


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PATH
    apps = read_seed(path)
    with get_sessionmaker()() as session:
        inserted = import_seed(session, apps)
    print(f"Imported {inserted} of {len(apps)} rows from {path}")


if __name__ == "__main__":
    main()
