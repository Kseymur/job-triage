"""One-time login of the Telegram reader account (interactive: phone, code, 2FA).

    uv run python -m job_triage.scripts.telegram_auth

Use the separate reader account, not the user's main one. The session is saved to
TELETHON_SESSION_PATH (chmod 600). Needs TELEGRAM_API_ID / TELEGRAM_API_HASH in .env.
"""

import asyncio
import sys

from job_triage.settings import get_settings
from job_triage.sources.telegram import make_client


async def login() -> None:
    settings = get_settings()
    if settings.telegram_api_id is None or settings.telegram_api_hash is None:
        sys.exit("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env (from my.telegram.org).")
    path = settings.telethon_session_path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    api_hash = settings.telegram_api_hash.get_secret_value()
    client = make_client(path, settings.telegram_api_id, api_hash)
    # `start()` asks for the phone number, the login code and the 2FA password in the terminal.
    await client.start()
    me = await client.get_me()
    await client.disconnect()

    session_file = path if path.suffix == ".session" else path.with_name(path.name + ".session")
    session_file.chmod(0o600)
    print(f"Logged in as @{me.username or me.id}. Session: {session_file}")


if __name__ == "__main__":
    asyncio.run(login())
