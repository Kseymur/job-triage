import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from job_triage.db.source_items import max_seq_by_feed, store_new_items
from job_triage.db.tables import SourceItemRow
from job_triage.sources.base import SourceError
from job_triage.sources.telegram import TelegramReader, load_channels
from job_triage.worker import ingest_telegram
from tests.conftest import ROOT

POSTS: dict[str, list[dict[str, Any]]] = json.loads(
    (ROOT / "tests/fixtures/telegram/posts.json").read_text(encoding="utf-8")
)
FIRST_SINCE = datetime(2026, 11, 1, tzinfo=UTC)


@dataclass
class FakeMessage:
    id: int
    date: datetime
    text: str


class FakeClient:
    """Stands in for telethon.TelegramClient: serves fixture posts, records calls."""

    def __init__(
        self, posts: dict[str, list[dict[str, Any]]], authorized: bool = True, broken: str = ""
    ) -> None:
        self.posts = posts
        self.authorized = authorized
        self.broken = broken  # a channel whose read fails
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.connected = False

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:
        return self.authorized

    def iter_messages(self, channel: str, **kwargs: Any) -> AsyncIterator[FakeMessage]:
        self.calls.append((channel, kwargs))
        return self._iter(channel, kwargs)

    async def _iter(self, channel: str, kwargs: dict[str, Any]) -> AsyncIterator[FakeMessage]:
        if channel == self.broken:
            raise ValueError("No user has this username")
        for p in self.posts.get(channel, []):
            msg = FakeMessage(p["id"], datetime.fromisoformat(p["date"]), p["text"])
            if "min_id" in kwargs and msg.id <= kwargs["min_id"]:
                continue
            if "offset_date" in kwargs and msg.date <= kwargs["offset_date"]:
                continue
            yield msg


def reader_for(client: FakeClient) -> TelegramReader:
    return TelegramReader(lambda: client)


# --- config ----------------------------------------------------------------------------


def test_channel_config_loads() -> None:
    channels = load_channels(ROOT / "config/telegram_channels.example.yaml")
    assert "example_jobs_channel" in channels and len(channels) == len(set(channels))


@pytest.mark.parametrize("bad", ["@example_jobs", "https://t.me/example_jobs", "ab"])
def test_channel_config_rejects_non_usernames(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "channels.yaml"
    path.write_text(f"channels: ['{bad}']\n")
    with pytest.raises(ValidationError):
        load_channels(path)


# --- reader ----------------------------------------------------------------------------


def test_first_run_reads_since_date_and_skips_empty_posts() -> None:
    client = FakeClient(POSTS)
    items = reader_for(client).fetch(["example_jobs", "remote_ai_jobs"], {}, FIRST_SINCE)

    # 1202 has no text (a photo without caption): skipped. Non-job posts are kept: extract decides.
    assert [i.external_id for i in items] == [
        "example_jobs/1201",
        "example_jobs/1203",
        "remote_ai_jobs/88",
        "remote_ai_jobs/89",
    ]
    first = items[0]
    assert first.source == "telegram" and first.feed == "example_jobs" and first.seq == 1201
    assert first.url == "https://t.me/example_jobs/1201"
    assert "[Откликнуться](https://jobs.example.com/neurolab/ai-engineer)" in first.text
    assert first.published_at == datetime(2026, 11, 5, 9, 12, tzinfo=UTC)
    assert client.calls[0] == (
        "example_jobs",
        {"offset_date": FIRST_SINCE, "reverse": True, "limit": 500},
    )
    assert not client.connected  # disconnected afterwards


def test_cursor_reads_after_last_message_id() -> None:
    client = FakeClient(POSTS)
    items = reader_for(client).fetch(["example_jobs"], {"example_jobs": 1201}, FIRST_SINCE)

    assert [i.seq for i in items] == [1203]
    assert client.calls[0] == ("example_jobs", {"min_id": 1201, "reverse": True, "limit": 500})


def test_broken_channel_does_not_stop_others() -> None:
    client = FakeClient(POSTS, broken="example_jobs")
    items = reader_for(client).fetch(["example_jobs", "remote_ai_jobs"], {}, FIRST_SINCE)

    assert {i.feed for i in items} == {"remote_ai_jobs"}


def test_not_logged_in_raises() -> None:
    client = FakeClient(POSTS, authorized=False)
    with pytest.raises(SourceError, match="telegram_auth"):
        reader_for(client).fetch(["example_jobs"], {}, FIRST_SINCE)
    assert not client.connected


# --- storage and worker step -----------------------------------------------------------


def test_store_is_idempotent_and_cursor_advances(migrated_db_url: str) -> None:
    engine = create_engine(migrated_db_url)
    sm = sessionmaker(engine)
    items = reader_for(FakeClient(POSTS)).fetch(list(POSTS), {}, FIRST_SINCE)

    with sm() as s:
        assert store_new_items(s, items) == 4
        assert store_new_items(s, items) == 0
        assert max_seq_by_feed(s, "telegram") == {"example_jobs": 1203, "remote_ai_jobs": 89}
    engine.dispose()


def test_ingest_telegram_twice_stores_once(migrated_db_url: str) -> None:
    engine = create_engine(migrated_db_url)
    sm = sessionmaker(engine)
    channels = list(POSTS)

    # The window is counted back from today while the fixture dates are fixed, so it must
    # be wide enough to cover them whenever the test runs.
    days = (datetime.now(UTC) - FIRST_SINCE).days + 1
    assert ingest_telegram(sm, reader_for(FakeClient(POSTS)), channels, first_run_days=days) == 4
    second = FakeClient(POSTS)
    assert ingest_telegram(sm, reader_for(second), channels, first_run_days=days) == 0
    # The second run continues from the stored cursors.
    assert [c[1].get("min_id") for c in second.calls] == [1203, 89]

    with sm() as s:
        statuses = set(s.scalars(select(SourceItemRow.status)))
    assert statuses == {"NEW"}
    engine.dispose()


def test_ingest_telegram_logs_and_survives_errors(migrated_db_url: str) -> None:
    engine = create_engine(migrated_db_url)
    client = FakeClient(POSTS, authorized=False)

    assert ingest_telegram(sessionmaker(engine), reader_for(client), list(POSTS), 7) == 0
    engine.dispose()
