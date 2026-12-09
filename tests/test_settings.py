import shutil
from pathlib import Path

import pytest

from job_triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_env_example_loads_and_matches_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`.env.example` as-is (empty values, inline comments) loads; it names the same
    models as the class defaults, and `~` in paths is expanded."""
    shutil.copy(ROOT / ".env.example", tmp_path / ".env")
    monkeypatch.chdir(tmp_path)

    s = Settings()

    defaults = Settings.model_fields
    assert s.llm_model_cheap == defaults["llm_model_cheap"].default
    assert s.llm_model_mid == defaults["llm_model_mid"].default
    assert s.openai_api_key is None and s.telegram_owner_chat_id is None
    assert s.telethon_session_path == Path.home() / ".config/job-triage/reader.session"
