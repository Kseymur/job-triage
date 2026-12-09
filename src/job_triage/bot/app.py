"""aiogram handlers and the background sender.

Async, briefly: aiogram runs on asyncio. Handlers are `async def`; anything slow and
synchronous (Postgres, LangGraph) goes through `await asyncio.to_thread(...)`, which runs
it in a worker thread so the bot keeps answering meanwhile. The sender is a background
task (`asyncio.create_task`) that loops forever next to the polling loop.
"""

import asyncio
import contextlib
import re

import structlog
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, Message
from sqlalchemy.orm import Session, sessionmaker

from job_triage.alerts import mark_alert_sent, unsent_alerts
from job_triage.bot import service
from job_triage.bot.cards import (
    EDIT_REF,
    LabelCallback,
    ReviewCallback,
    card_text,
    edit_prompt,
    keyboard,
    review_keyboard,
    review_text,
    stats_text,
)
from job_triage.models import JobState

log = structlog.get_logger(__name__)

SEND_EVERY_S = 30
# Pause between messages to one chat: Telegram allows about one per second.
SEND_PAUSE_S = 1.1

_EDIT_REF_RE = re.compile(re.escape(EDIT_REF) + r"(\S+)\s*$")


def build_router(
    owner_chat_id: int,
    make_session: sessionmaker[Session],
    open_graph: service.GraphOpener,
    open_prepare: service.PrepareOpener,
) -> Router:
    router = Router()
    # Only the user's chat: updates from anyone else never reach the handlers below.
    router.message.filter(F.chat.id == owner_chat_id)
    router.callback_query.filter(F.message.chat.id == owner_chat_id)

    @router.message(Command("start"))
    async def start(message: Message) -> None:
        await message.answer(
            "Job cards will arrive here. Apply on a card orders a cover letter; it comes "
            "back as a review card. /stats shows your labels."
        )

    @router.message(Command("stats"))
    async def stats(message: Message) -> None:
        a = await asyncio.to_thread(service.current_agreement, make_session)
        await message.answer(stats_text(a))

    @router.callback_query(LabelCallback.filter())
    async def on_label(query: CallbackQuery, callback_data: LabelCallback) -> None:
        result = await asyncio.to_thread(
            service.press, make_session, open_graph, callback_data.job, callback_data.action
        )
        if result is None:
            await query.answer("Job not found", show_alert=True)
            return
        await query.answer("Resumed" if result.resumed else "Saved")
        if isinstance(query.message, Message):
            # Editing to the same text raises "message is not modified": harmless.
            with contextlib.suppress(TelegramBadRequest):
                await query.message.edit_text(
                    card_text(result.job, callback_data.action),
                    reply_markup=keyboard(result.job.id),
                    disable_web_page_preview=True,
                )

    async def show_review(message: Message, card: service.ReviewCard) -> None:
        """Redraw a review card after a decision; buttons stay only while it waits."""
        waiting = card.job.state == JobState.NEEDS_REVIEW
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_text(
                review_text(card.job, card.app, card.earlier),
                reply_markup=review_keyboard(card.job.id, card.regenerations_left)
                if waiting
                else None,
                disable_web_page_preview=True,
            )

    @router.callback_query(ReviewCallback.filter())
    async def on_review(query: CallbackQuery, callback_data: ReviewCallback) -> None:
        if callback_data.action == "edit":
            # Nothing changes yet: the corrected text comes as their reply to this prompt.
            card = await asyncio.to_thread(service.review_card, make_session, callback_data.job)
            if card is None or card.job.state != JobState.NEEDS_REVIEW:
                await query.answer("This letter is no longer waiting", show_alert=True)
                return
            await query.answer()
            if isinstance(query.message, Message):
                await query.message.answer(edit_prompt(card.job), reply_markup=ForceReply())
            return
        result = await asyncio.to_thread(
            service.review_press,
            make_session,
            open_prepare,
            callback_data.job,
            callback_data.action,
        )
        if result is None:
            await query.answer("Job not found", show_alert=True)
            return
        notice = {
            "done": "Saved",
            "not_waiting": "This letter is no longer waiting",
            "no_regenerations": "No regenerations left for this job",
        }[result.status]
        await query.answer(notice, show_alert=result.status != "done")
        if isinstance(query.message, Message):
            await show_review(query.message, result.card)

    # The user's reply to an edit prompt: the corrected letter. ForceReply opens the reply box.
    @router.message(F.reply_to_message.text.regexp(_EDIT_REF_RE, mode="search").as_("ref"), F.text)
    async def on_edit_reply(message: Message, ref: re.Match[str]) -> None:
        result = await asyncio.to_thread(
            service.review_press, make_session, open_prepare, ref.group(1), "edit", message.text
        )
        if result is None or result.status != "done":
            await message.reply("This letter is no longer waiting, the text was not saved.")
            return
        await message.reply(
            "✏️ Saved as the final letter. Press Sent on the card once you have applied."
        )

    return router


async def send_pending(bot: Bot, owner_chat_id: int, make_session: sessionmaker[Session]) -> int:
    """Send alerts, digest cards and review cards not sent yet; mark each as sent.
    Returns cards and alerts sent (a review card is two messages: the card and the letter)."""
    sent = 0
    alerts = await asyncio.to_thread(_unsent_alerts, make_session)
    for alert_id, text in alerts:
        await bot.send_message(owner_chat_id, f"🚨 {text}", parse_mode=None)
        await asyncio.to_thread(_mark_alert, make_session, alert_id)
        sent += 1
        await asyncio.sleep(SEND_PAUSE_S)
    for job in await asyncio.to_thread(service.unsent_cards, make_session):
        await bot.send_message(
            owner_chat_id,
            card_text(job),
            reply_markup=keyboard(job.id),
            disable_web_page_preview=True,
        )
        await asyncio.to_thread(service.mark_card_sent, make_session, job.id)
        log.info("card_sent", job_id=job.id)
        sent += 1
        await asyncio.sleep(SEND_PAUSE_S)
    for card in await asyncio.to_thread(service.unsent_reviews, make_session):
        await bot.send_message(
            owner_chat_id,
            review_text(card.job, card.app, card.earlier),
            reply_markup=review_keyboard(card.job.id, card.regenerations_left),
            disable_web_page_preview=True,
        )
        await asyncio.sleep(SEND_PAUSE_S)
        # The letter alone and as plain text: one tap copies exactly what they will send.
        await bot.send_message(owner_chat_id, card.letter, parse_mode=None)
        await asyncio.to_thread(service.mark_review_sent, make_session, card.job.id)
        log.info("review_card_sent", job_id=card.job.id)
        sent += 1
        await asyncio.sleep(SEND_PAUSE_S)
    return sent


async def sender_loop(bot: Bot, owner_chat_id: int, make_session: sessionmaker[Session]) -> None:
    while True:
        try:
            await send_pending(bot, owner_chat_id, make_session)
        except Exception:
            log.exception("send_failed")  # e.g. Telegram down: try again next round
        await asyncio.sleep(SEND_EVERY_S)


def _unsent_alerts(make_session: sessionmaker[Session]) -> list[tuple[int, str]]:
    with make_session() as s:
        return [(a.id, a.text) for a in unsent_alerts(s)]


def _mark_alert(make_session: sessionmaker[Session], alert_id: int) -> None:
    with make_session() as s:
        mark_alert_sent(s, alert_id)


def build_dispatcher(
    owner_chat_id: int,
    make_session: sessionmaker[Session],
    open_graph: service.GraphOpener,
    open_prepare: service.PrepareOpener,
) -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(build_router(owner_chat_id, make_session, open_graph, open_prepare))
    tasks: set[asyncio.Task[None]] = set()

    @dp.startup()
    async def start_sender(bot: Bot) -> None:
        task = asyncio.create_task(sender_loop(bot, owner_chat_id, make_session))
        tasks.add(task)  # keep a reference so the task is not garbage-collected

    @dp.shutdown()
    async def stop_sender() -> None:
        for task in tasks:
            task.cancel()

    return dp
