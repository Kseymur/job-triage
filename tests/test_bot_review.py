"""Review cards in the bot: texts, decisions, the edit-by-reply flow (no network, no LLM)."""

from datetime import UTC, date, datetime
from typing import Any

import pytest
from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy.orm import Session, sessionmaker

from job_triage.bot import service
from job_triage.bot.app import build_dispatcher, send_pending
from job_triage.bot.cards import (
    EDIT_REF,
    ReviewCallback,
    edit_prompt,
    how_to_apply,
    review_keyboard,
    review_text,
)
from job_triage.db.tables import ApplicationRow, JobRow
from job_triage.models import JobState
from tests.helpers import (
    OWNER,
    FakeLetter,
    FakeSession,
    application,
    draft,
    draft_pending,
    press,
    reviews,
    state,
    waiting,
)

LETTER = "Hello!\n\nI built REST APIs.\n\nI'd be glad to talk!"


# --- texts ---------------------------------------------------------------------------------


def job_row(**kw: Any) -> JobRow:
    base: dict[str, Any] = {
        "id": "a" * 64,
        "title": "AI <b>Engineer</b>",
        "company": "R&D Labs",
        "url": "https://t.me/chan/1",
        "state": JobState.NEEDS_REVIEW,
        "apply_channel": "email",
        "apply_target": "hr@acme.example",
        "gate_result": {"decision": "apply", "injection_suspected": True},
    }
    return JobRow(**(base | kw))


def test_review_card_shows_how_to_apply_and_warnings() -> None:
    app = ApplicationRow(
        review_reason="Paragraph 1 has a number that is not in its facts: 300. | <i>x</i>",
        regenerations=0,
    )
    earlier = [
        ApplicationRow(title="ML <Engineer>", applied_on=date(2026, 9, 1), outcome="rejected")
    ]

    text = review_text(job_row(details_url="https://acme.example/jobs/1"), app, earlier)

    assert "Apply: email <code>hr@acme.example</code>" in text
    assert 'Vacancy page: <a href="https://acme.example/jobs/1">' in text
    assert "• Paragraph 1 has a number that is not in its facts: 300." in text
    assert "• &lt;i&gt;x&lt;/i&gt;" in text
    assert "may contain instructions for the AI" in text
    assert "Already applied to this company on 2026-09-01: ML &lt;Engineer&gt;, rejected" in text


@pytest.mark.parametrize(
    ("channel", "target", "shown"),
    [
        ("tg_contact", "@recruiter_hr", "Telegram @recruiter_hr"),
        (
            "ats_form",
            "https://x.example/f?a=1&b=2",
            'form <a href="https://x.example/f?a=1&amp;b=2">',
        ),
        ("unknown", None, "see the post"),
        ("email", None, "see the post"),
    ],
)
def test_how_to_apply(channel: str, target: str | None, shown: str) -> None:
    assert how_to_apply(job_row(apply_channel=channel, apply_target=target)).startswith(shown)


def test_review_keyboard_drops_regenerate_when_none_left() -> None:
    def actions(left: int) -> list[str]:
        rows = review_keyboard("f" * 64, left).inline_keyboard
        return [ReviewCallback.unpack(b.callback_data).action for r in rows for b in r]  # type: ignore[arg-type]

    assert actions(2) == ["sent", "edit", "regenerate", "decline"]
    assert actions(0) == ["sent", "edit", "decline"]
    datas = [b.callback_data for r in review_keyboard("f" * 64, 2).inline_keyboard for b in r]
    assert all(d is not None and len(d.encode()) <= 64 for d in datas)  # Telegram's limit


# --- service -------------------------------------------------------------------------------


def test_only_letters_waiting_without_a_card_are_listed(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    waiting(url, sm, 1, 2)

    assert {c.job.id for c in service.unsent_reviews(sm)} == {"job-1", "job-2"}
    service.mark_review_sent(sm, "job-1")
    press_result = service.review_press(sm, service.prepare_opener(url, sm), "job-2", "decline")
    assert press_result is not None
    assert service.unsent_reviews(sm) == []  # one sent, one no longer waiting


def test_earlier_applications_to_the_company_are_found(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    with sm() as s:
        s.add_all(
            [
                ApplicationRow(
                    source="manual",
                    company_norm="company 1",
                    title="ML Engineer",
                    applied_on=date(2026, 8, 1),
                    outcome="no_reply",
                ),
                ApplicationRow(
                    source="manual", company_norm="other", title="x", applied_on=date(2026, 8, 2)
                ),
            ]
        )
        s.commit()
    waiting(url, sm, 1)

    card = service.unsent_reviews(sm)[0]

    # Its own application (not sent yet) and other companies are not "earlier".
    assert [(a.title, a.outcome) for a in card.earlier] == [("ML Engineer", "no_reply")]


def test_sent_records_the_decision(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    waiting(url, sm, 1)

    result = press(url, sm, "sent")

    assert result.status == "done" and result.card.job.state == JobState.SUBMITTED
    (review,) = reviews(sm)
    assert (review.kind, review.label) == ("review_decision", "sent")
    assert review.payload == {"regenerations": 0}
    assert application(sm).letter_final == LETTER


def test_edit_then_sent_keeps_draft_and_final(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    waiting(url, sm, 1)
    mine = "Hello!\n\nMy own words.\nI'd be glad to talk!"

    edited = press(url, sm, "edit", mine)
    assert edited.status == "done" and edited.card.job.state == JobState.NEEDS_REVIEW
    assert edited.card.letter == mine
    press(url, sm, "sent")

    first, second = reviews(sm)
    assert [r.label for r in (first, second)] == ["edit", "sent"]
    app = application(sm)
    assert (app.letter_draft, app.letter_final) == (LETTER, mine)


def test_regenerate_until_none_left(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    waiting(url, sm, 1)

    for used in (1, 2):
        result = press(url, sm, "regenerate")
        assert result.status == "done" and result.card.job.state == JobState.TO_DRAFT
        draft_pending(url, sm, FakeLetter(draft(f"Letter {used}.")))
    refused = press(url, sm, "regenerate")

    assert refused.status == "no_regenerations"
    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    assert [r.label for r in reviews(sm)] == ["regenerate", "regenerate"]  # the refusal is not one


def test_press_on_an_old_card_changes_nothing(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    waiting(url, sm, 1)
    press(url, sm, "decline")

    late = press(url, sm, "sent")

    assert late.status == "not_waiting"
    assert state(sm, "job-1") == JobState.SKIPPED and len(reviews(sm)) == 1
    assert application(sm).applied_on is None
    assert service.review_press(sm, service.prepare_opener(url, sm), "nope", "sent") is None


def test_apply_after_decline_drafts_a_new_letter(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    waiting(url, sm, 1)
    press(url, sm, "decline")

    again = service.press(sm, service.graph_opener(url, sm), "job-1", "apply")
    assert again is not None and again.queued and again.job.state == JobState.TO_DRAFT
    assert draft_pending(url, sm, FakeLetter(draft("Second letter."))) == 1

    # A fresh run on the same thread: a new card for the new letter, still one application.
    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    assert [c.job.id for c in service.unsent_reviews(sm)] == ["job-1"]
    assert "Second letter." in (application(sm).letter_draft or "")
    assert press(url, sm, "sent").status == "done"
    assert state(sm, "job-1") == JobState.SUBMITTED


def test_review_decisions_do_not_count_as_gate_labels(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    waiting(url, sm, 1)
    press(url, sm, "sent")
    assert service.current_agreement(sm).labels.total() == 0


# --- Telegram side -------------------------------------------------------------------------


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> tuple[Bot, FakeSession]:
    monkeypatch.setattr("job_triage.bot.app.SEND_PAUSE_S", 0)
    session = FakeSession()
    return Bot("42:TEST", session=session), session


async def test_review_card_is_the_card_and_the_letter(
    db: tuple[str, sessionmaker[Session]], telegram: tuple[Bot, FakeSession]
) -> None:
    url, sm = db
    bot, session = telegram
    waiting(url, sm, 1, 2)

    assert await send_pending(bot, OWNER, sm) == 2
    assert await send_pending(bot, OWNER, sm) == 0  # marked sent

    assert [type(c).__name__ for c in session.calls] == ["SendMessage"] * 4  # no documents
    card, letter = session.calls[:2]
    assert isinstance(card, SendMessage) and "📝 <b>Letter ready</b>" in card.text
    assert card.reply_markup is not None
    # The letter goes alone and unformatted, so copying it gives exactly the letter.
    assert isinstance(letter, SendMessage) and (letter.text, letter.parse_mode) == (LETTER, None)
    assert application(sm).review_card_sent_at is not None


def callback(action: str, message_id: int = 10) -> Update:
    chat = Chat(id=OWNER, type="private")
    user = User(id=OWNER, is_bot=False, first_name="K")
    return Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb",
            from_user=user,
            chat_instance="ci",
            data=ReviewCallback(action=action, job="job-1").pack(),  # type: ignore[arg-type]
            message=Message(message_id=message_id, date=datetime.now(UTC), chat=chat, text="card"),
        ),
    )


def reply(text: str, to_text: str, chat_id: int = OWNER) -> Update:
    chat = Chat(id=chat_id, type="private")
    return Update(
        update_id=2,
        message=Message(
            message_id=21,
            date=datetime.now(UTC),
            chat=chat,
            from_user=User(id=chat_id, is_bot=False, first_name="K"),
            text=text,
            reply_to_message=Message(
                message_id=20, date=datetime.now(UTC), chat=chat, text=to_text
            ),
        ),
    )


def dispatcher(url: str, sm: sessionmaker[Session]) -> Any:
    return build_dispatcher(
        OWNER, sm, service.graph_opener(url, sm), service.prepare_opener(url, sm)
    )


async def test_sent_button_submits_and_removes_the_buttons(
    db: tuple[str, sessionmaker[Session]], telegram: tuple[Bot, FakeSession]
) -> None:
    url, sm = db
    bot, session = telegram
    waiting(url, sm, 1)

    await dispatcher(url, sm).feed_update(bot, callback("sent"))

    assert state(sm, "job-1") == JobState.SUBMITTED
    edit = next(c for c in session.calls if isinstance(c, EditMessageText))
    assert "✅ You applied. Saved." in edit.text and edit.reply_markup is None


async def test_edit_button_asks_for_a_reply_and_the_reply_is_saved(
    db: tuple[str, sessionmaker[Session]], telegram: tuple[Bot, FakeSession]
) -> None:
    url, sm = db
    bot, session = telegram
    waiting(url, sm, 1)
    dp = dispatcher(url, sm)

    await dp.feed_update(bot, callback("edit"))

    prompt = next(c for c in session.calls if isinstance(c, SendMessage))
    assert f"{EDIT_REF}job-1" in prompt.text and prompt.reply_markup is not None
    assert application(sm).letter_final is None and reviews(sm) == []  # nothing changed yet

    # Telegram shows the user the prompt as plain text; they reply to it.
    with sm() as s:
        row = s.get(JobRow, "job-1")
        assert row is not None
        shown = edit_prompt(row).replace("<b>", "").replace("</b>", "")
        shown = shown.replace("<code>", "").replace("</code>", "")
    await dp.feed_update(bot, reply("Hello!\nMy own letter.", to_text=shown))

    assert application(sm).letter_final == "Hello!\nMy own letter."
    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    assert "Saved as the final letter" in session.calls[-1].text  # type: ignore[attr-defined]


async def test_reply_is_ignored_from_strangers_and_for_other_messages(
    db: tuple[str, sessionmaker[Session]], telegram: tuple[Bot, FakeSession]
) -> None:
    url, sm = db
    bot, session = telegram
    waiting(url, sm, 1)
    dp = dispatcher(url, sm)

    await dp.feed_update(bot, reply("Evil letter", to_text=f"{EDIT_REF}job-1", chat_id=999))
    await dp.feed_update(bot, reply("Just a comment", to_text="Some other message"))

    assert application(sm).letter_final is None and session.calls == []


async def test_reply_for_a_letter_no_longer_waiting_is_not_saved(
    db: tuple[str, sessionmaker[Session]], telegram: tuple[Bot, FakeSession]
) -> None:
    url, sm = db
    bot, session = telegram
    waiting(url, sm, 1)
    press(url, sm, "sent")

    await dispatcher(url, sm).feed_update(bot, reply("Too late", to_text=f"{EDIT_REF}job-1"))

    assert application(sm).letter_final == LETTER
    assert "no longer waiting" in session.calls[-1].text  # type: ignore[attr-defined]
