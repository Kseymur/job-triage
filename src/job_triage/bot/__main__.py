"""Run the bot: `uv run python -m job_triage.bot`."""

import asyncio
import sys

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from job_triage.bot.app import build_dispatcher
from job_triage.bot.service import graph_opener, prepare_opener
from job_triage.db import get_sessionmaker
from job_triage.settings import get_settings


async def main() -> None:
    settings = get_settings()
    if settings.telegram_bot_token is None or settings.telegram_owner_chat_id is None:
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID in .env.")
    sm = get_sessionmaker()
    bot = Bot(
        settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = build_dispatcher(
        settings.telegram_owner_chat_id,
        sm,
        graph_opener(settings.database_url, sm),
        prepare_opener(settings.database_url, sm),
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
