from datetime import UTC, date, datetime

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from job_triage.db.tables import ApplicationRow, JobRow
from job_triage.models import JobState
from tests.conftest import alembic_config


def _job(job_id: str) -> JobRow:
    return JobRow(
        id=job_id,
        source="hh",
        external_id=job_id,
        url=f"https://hh.ru/vacancy/{job_id}",
        title="AI engineer",
        description="...",
        language="en",
        apply_channel="hh_button",
        fetched_at=datetime.now(UTC),
        dedupe_key=f"acme|ai engineer|{job_id}",
    )


def test_upgrade_and_downgrade_on_fresh_db(fresh_db_url: str) -> None:
    cfg = alembic_config(fresh_db_url)
    command.upgrade(cfg, "head")

    # That the migrations match the models: `test_alembic_ignores_checkpoint_tables`.
    engine = create_engine(fresh_db_url)
    assert "jobs" in inspect(engine).get_table_names()
    engine.dispose()

    command.downgrade(cfg, "base")
    engine = create_engine(fresh_db_url)
    assert "jobs" not in inspect(engine).get_table_names()
    engine.dispose()


def test_application_uniqueness(migrated_db_url: str) -> None:
    engine = create_engine(migrated_db_url)

    with Session(engine) as s:
        s.add(_job("1"))
        s.commit()
        job = s.get(JobRow, "1")
        assert job is not None
        assert job.state == JobState.NEW

        # Many manual applications may have job_id = NULL.
        s.add_all(
            [
                ApplicationRow(source="manual", company_norm="a", applied_on=date(2026, 1, 1)),
                ApplicationRow(source="manual", company_norm="b", applied_on=date(2026, 1, 1)),
            ]
        )
        s.commit()

        # A job_id, when set, is unique.
        s.add(ApplicationRow(source="pipeline", job_id="1"))
        s.commit()
        s.add(ApplicationRow(source="pipeline", job_id="1"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()

        # Seed key (applied_on, company_norm, title) is unique even when title is NULL.
        s.add(ApplicationRow(source="manual", company_norm="a", applied_on=date(2026, 1, 1)))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()

    engine.dispose()
