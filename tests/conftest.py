import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from job_triage.settings import get_settings

# A test module that imports litellm before `job_triage.llm.gateway` would otherwise make
# it download its price table: tests run without network.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

ROOT = Path(__file__).resolve().parents[1]


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"), toml_file=str(ROOT / "pyproject.toml"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest.fixture
def fresh_db_url() -> Iterator[str]:
    """URL of a new, empty database on the local Postgres; dropped after the test.

    Skips the test when Postgres is not running (`docker compose up -d postgres`).
    """
    admin_url = make_url(get_settings().database_url)
    name = f"job_triage_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError as e:
        admin.dispose()
        pytest.skip(f"Postgres not reachable: {e.orig}")
    try:
        yield admin_url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def migrated_db_url(fresh_db_url: str) -> str:
    """A fresh database with all migrations applied."""
    command.upgrade(alembic_config(fresh_db_url), "head")
    return fresh_db_url


@pytest.fixture
def db(migrated_db_url: str) -> Iterator[tuple[str, sessionmaker[Session]]]:
    """The migrated database's URL and a session factory for it."""
    engine = create_engine(migrated_db_url)
    yield migrated_db_url, sessionmaker(engine, expire_on_commit=False)
    engine.dispose()
