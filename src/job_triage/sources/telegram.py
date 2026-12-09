"""Telegram job channels, read with Telethon (read-only).

Docs: https://docs.telethon.dev/en/stable/ (TelegramClient.iter_messages)
- A separate reader account, not the user's main one; its session file grants full access
  to that account (TELETHON_SESSION_PATH, chmod 600). Login once with
  `uv run python -m job_triage.scripts.telegram_auth`.
- Read-only by design (CLAUDE.md rule 5): this module only calls `connect`,
  `is_user_authorized`, `iter_messages` and `disconnect`. It never sends messages,
  joins channels or reacts. Public channels can be read without joining.
- FloodWait: Telethon sleeps automatically for waits up to `flood_sleep_threshold`.

Async: Telethon is an asyncio library. `TelegramReader.fetch` is a normal (sync) function
that runs the async code with `asyncio.run`, so the rest of the pipeline stays sync.
"""

import asyncio
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
import yaml
from pydantic import BaseModel, field_validator

from job_triage.models import SourceItem
from job_triage.normalize import TELEGRAM_USERNAME
from job_triage.sources.base import SourceError

log = structlog.get_logger(__name__)

DEFAULT_CHANNELS_PATH = Path("config/telegram_channels.yaml")
# Safety cap per channel and run; the next run continues from the cursor.
MAX_POSTS_PER_RUN = 500
_USERNAME_RE = re.compile(rf"^{TELEGRAM_USERNAME}$")


class ChannelList(BaseModel):
    channels: list[str]

    @field_validator("channels")
    @classmethod
    def _usernames(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if not _USERNAME_RE.match(c)]
        if bad:
            raise ValueError(f"not Telegram usernames (no @ or t.me/ prefix): {bad}")
        return v


def load_channels(path: Path = DEFAULT_CHANNELS_PATH) -> list[str]:
    with path.open(encoding="utf-8") as f:
        return ChannelList.model_validate(yaml.safe_load(f)).channels


def make_client(session_path: Path, api_id: int, api_hash: str) -> Any:
    """A Telethon client for the reader account (imported here: only this module uses it)."""
    from telethon import TelegramClient

    return TelegramClient(str(session_path), api_id, api_hash)


class TelegramReader:
    def __init__(self, client_factory: Callable[[], Any]) -> None:
        # A factory, not a client: Telethon binds a client to the event loop it runs in,
        # and every `fetch` call runs in a fresh loop (`asyncio.run`).
        self._client_factory = client_factory

    def fetch(
        self, channels: list[str], cursors: dict[str, int], first_since: datetime
    ) -> list[SourceItem]:
        """New posts from each channel: after the cursor (last stored message id), or
        published after `first_since` for a channel never read before.

        A channel that cannot be read is logged and skipped. Raises SourceError when the
        reader account is not logged in.
        """
        return asyncio.run(self._fetch(channels, cursors, first_since))

    async def _fetch(
        self, channels: list[str], cursors: dict[str, int], first_since: datetime
    ) -> list[SourceItem]:
        client = self._client_factory()
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise SourceError(
                    "telegram: reader account not logged in; run "
                    "`uv run python -m job_triage.scripts.telegram_auth`"
                )
            items: list[SourceItem] = []
            for channel in channels:
                try:
                    items += await self._fetch_channel(
                        client, channel, cursors.get(channel), first_since
                    )
                except Exception:
                    log.exception("telegram_channel_failed", channel=channel)
            return items
        finally:
            await client.disconnect()

    async def _fetch_channel(
        self, client: Any, channel: str, cursor: int | None, first_since: datetime
    ) -> list[SourceItem]:
        # reverse=True: oldest first, so min_id / offset_date act as lower bounds.
        if cursor is not None:
            messages = client.iter_messages(
                channel, min_id=cursor, reverse=True, limit=MAX_POSTS_PER_RUN
            )
        else:
            messages = client.iter_messages(
                channel, offset_date=first_since, reverse=True, limit=MAX_POSTS_PER_RUN
            )
        now = datetime.now(UTC)
        items = []
        # `async for` pulls messages page by page from Telegram as the loop advances.
        async for message in messages:
            # `.text` keeps links as markdown ([Откликнуться](https://...)); empty for
            # photos without a caption and for service messages.
            text = (message.text or "").strip()
            if not text:
                continue
            items.append(
                SourceItem(
                    source="telegram",
                    feed=channel,
                    seq=message.id,
                    external_id=f"{channel}/{message.id}",
                    url=f"https://t.me/{channel}/{message.id}",
                    text=text,
                    published_at=message.date,
                    fetched_at=now,
                )
            )
        log.info("telegram_channel_read", channel=channel, posts=len(items), cursor=cursor)
        return items
