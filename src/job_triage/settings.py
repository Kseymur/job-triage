"""Runtime settings read from the environment and `.env`.

`.env.example` owns the list of settings and their defaults; keep this class in sync
with it.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # `KEY=` in .env means "not set", so the default applies.
        env_ignore_empty=True,
        extra="ignore",
        validate_default=True,  # so defaults like "~/..." go through validators too
    )

    # Database
    database_url: str = "postgresql+psycopg://job_triage:job_triage@localhost:5433/job_triage"

    # OpenAI Platform (via LiteLLM)
    openai_api_key: SecretStr | None = None
    llm_model_cheap: str = "gpt-6-luna"
    llm_model_mid: str = "gpt-6.1-terra"
    llm_daily_budget_usd: float = 1.5
    llm_monthly_budget_usd: float = 40.0

    # Worker schedule
    worker_interval_hours: float = 1.0
    draft_poll_seconds: float = 60.0

    # Telegram bot
    telegram_bot_token: SecretStr | None = None
    telegram_owner_chat_id: int | None = None

    # Telethon: separate reader account for job channels
    telegram_api_id: int | None = None
    telegram_api_hash: SecretStr | None = None
    telethon_session_path: Path = Path("~/.config/job-triage/reader.session")

    @field_validator("telethon_session_path")
    @classmethod
    def _expand_home(cls, v: Path) -> Path:
        return v.expanduser()


@lru_cache
def get_settings() -> Settings:
    return Settings()
