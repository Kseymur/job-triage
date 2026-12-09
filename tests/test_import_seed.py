from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from job_triage.db.tables import ApplicationRow
from job_triage.scripts.import_seed import import_seed, read_seed
from tests.conftest import ROOT

SEED = ROOT / "tests/fixtures/seed/manual_applications.csv"
HEADER = "applied_on,company,title,platform,apply_method,apply_target,outcome,notes\n"


def test_read_seed() -> None:
    apps = read_seed(SEED)

    assert len(apps) == 4
    assert all(a.source == "manual" and a.job_id is None for a in apps)
    assert all(a.company_norm for a in apps)
    assert sum(a.title is None for a in apps) == 1
    # The original row is kept verbatim, including notes and apply_method.
    assert all(a.raw is not None and set(a.raw) == set(HEADER.strip().split(",")) for a in apps)


def test_read_seed_rejects_unknown_values(tmp_path: Path) -> None:
    path = tmp_path / "seed.csv"
    path.write_text(HEADER + "2026-10-01,Acme,AI Engineer,hh,carrier_pigeon,,no_reply,\n")

    with pytest.raises(ValidationError):
        read_seed(path)


def test_import_is_idempotent(migrated_db_url: str) -> None:
    engine = create_engine(migrated_db_url)
    apps = read_seed(SEED)

    with Session(engine) as s:
        assert import_seed(s, apps) == 4
        assert import_seed(s, apps) == 0
        rows = s.scalars(select(ApplicationRow)).all()

    assert len(rows) == 4
    untitled = next(r for r in rows if r.title is None)
    assert untitled.company_norm == "brightwave"
    assert untitled.raw is not None and untitled.raw["platform"] == "linkedin"
    engine.dispose()
