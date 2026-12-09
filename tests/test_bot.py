"""Bot: cards, labels, resume, sender and the owner-only filter (no network)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from aiogram import Bot
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from job_triage.alerts import raise_alert
from job_triage.bot import service
from job_triage.bot.app import build_dispatcher, send_pending
from job_triage.bot.cards import JOB_ID_PREFIX, LabelCallback, card_text, keyboard, stats_text
from job_triage.db.jobs import set_state, store_new_jobs
from job_triage.db.tables import AlertRow, JobRow, ReviewRow
from job_triage.labels import agreement, latest_labels
from job_triage.models import GateResult, JobState
from tests.helpers import OWNER, FakeSession, gated, make_job


def job_row(sm: sessionmaker[Session], job_id: str) -> JobRow:
    with sm() as s:
        row = s.get(JobRow, job_id)
        assert row is not None
        return row


# --- cards -----------------------------------------------------------------------------


def row(**kw: Any) -> JobRow:
    gate = GateResult(
        decision="unclear",
        reason="Location <not stated> & format unclear",
        location_ok=None,
        industry_excluded=None,
        injection_suspected=True,
    )
    base: dict[str, Any] = {
        "id": "a" * 64,
        "title": "AI <b>Engineer</b>",
        "company": "R&D Labs",
        "url": "https://t.me/chan/1",
        "state": JobState.ASK_GATE,
        "gate_result": gate.model_dump(mode="json"),
    }
    return JobRow(**(base | kw))


def test_card_escapes_untrusted_text_and_flags() -> None:
    text = card_text(row())
    assert "<b>AI &lt;b&gt;Engineer&lt;/b&gt;</b>" in text
    assert "R&amp;D Labs" in text
    assert "Location &lt;not stated&gt; &amp; format unclear" in text
    assert "🟡 Gate: <b>unclear</b>" in text
    assert "instructions for the AI" in text
    assert "The gate is unsure" in text


@pytest.mark.parametrize(
    ("page_status", "line"),
    [
        ("ok", "📄 Full description read from the linked page."),
        ("blocked", "📄 Linked page not read (blocked): post text only."),
        (None, None),
    ],
)
def test_card_says_whether_the_linked_page_was_read(
    page_status: str | None, line: str | None
) -> None:
    text = card_text(row(page_status=page_status))
    assert (line in text) if line else ("📄" not in text)


def test_card_shows_label_and_outcome() -> None:
    text = card_text(row(state=JobState.SHORTLISTED), "apply")
    assert text.endswith("Your label: ✅ Apply → shortlisted")
    assert "The gate is unsure" not in text


def test_callback_data_fits_telegram_limit() -> None:
    markup = keyboard("f" * 64)
    datas = [b.callback_data for b in markup.inline_keyboard[0]]
    assert len(datas) == 3
    assert all(d is not None and len(d.encode()) <= 64 for d in datas)
    unpacked = LabelCallback.unpack(datas[0])  # type: ignore[arg-type]
    assert (unpacked.action, unpacked.job) == ("apply", "f" * JOB_ID_PREFIX)


# --- service: cards, presses, resume ---------------------------------------------------


def test_only_gated_unsent_jobs_get_cards(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "apply", "job-2": "reject", "job-3": "unclear"})
    with sm() as s:
        store_new_jobs(s, [make_job(4)])  # NEW: no card yet
        store_new_jobs(s, [make_job(5)])
        set_state(s, "job-5", JobState.FILTERED_OUT)

    assert {j.id for j in service.unsent_cards(sm)} == {"job-1", "job-2", "job-3"}
    service.mark_card_sent(sm, "job-1")
    assert {j.id for j in service.unsent_cards(sm)} == {"job-2", "job-3"}


def test_label_keeps_the_gate_decision_for_the_eval(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "reject"})

    service.press(sm, service.graph_opener(url, sm), "job-1", "apply")

    with sm() as s:
        review = s.scalars(select(ReviewRow)).one()
    assert (review.label, review.kind) == ("apply", "digest_label")
    # The label keeps what the gate said and where the job was, for the gate eval.
    assert review.payload == {"gate_decision": "reject", "job_state": "REJECTED"}


@pytest.mark.parametrize("label", ["skip", "not_sure"])
def test_other_labels_on_a_finished_job_only_record(
    db: tuple[str, sessionmaker[Session]], label: str
) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "apply"})

    result = service.press(sm, service.graph_opener(url, sm), "job-1", label)  # type: ignore[arg-type]

    assert result is not None and not result.queued
    assert result.job.state == JobState.SHORTLISTED


@pytest.mark.parametrize(
    ("state", "queued"),
    [
        (JobState.SHORTLISTED, True),
        (JobState.REJECTED, True),  # the gate was wrong: the user decides
        (JobState.DRAFT_FAILED, True),  # Apply retries a failed draft
        (JobState.TO_DRAFT, False),  # already queued
        (JobState.NEEDS_REVIEW, False),  # a letter is waiting for the user
        (JobState.SUBMITTED, False),
        (JobState.SKIPPED, True),  # declined the letter, changed their mind
    ],
)
def test_apply_queues_only_jobs_without_a_letter(
    db: tuple[str, sessionmaker[Session]], state: JobState, queued: bool
) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "apply"})
    with sm() as s:
        set_state(s, "job-1", state)

    result = service.press(sm, service.graph_opener(url, sm), "job-1", "apply")

    assert result is not None and result.queued is queued
    assert result.job.state == (JobState.TO_DRAFT if queued else state)


def test_not_sure_keeps_waiting_then_apply_resumes(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "unclear"})
    opener = service.graph_opener(url, sm)

    first = service.press(sm, opener, "job-1", "not_sure")
    assert first is not None and not first.resumed
    assert job_row(sm, "job-1").state == JobState.ASK_GATE

    second = service.press(sm, opener, "job-1", "apply")
    assert second is not None and second.resumed and second.queued
    assert second.job.state == JobState.TO_DRAFT  # gate question answered, letter queued

    # A later press is a relabel: recorded, nothing to resume, the letter stays queued.
    third = service.press(sm, opener, "job-1", "skip")
    assert third is not None and not third.resumed
    assert third.job.state == JobState.TO_DRAFT
    with sm() as s:
        labeled = latest_labels(s)
    assert [(j.job_id, j.label) for j in labeled] == [("job-1", "skip")]  # latest wins


def test_unknown_job(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    assert service.press(sm, service.graph_opener(url, sm), "nope", "apply") is None


def test_stats(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "apply", "job-2": "reject", "job-3": "reject", "job-4": "apply"})
    opener = service.graph_opener(url, sm)
    for job_id, label in [
        ("job-1", "apply"),
        ("job-2", "skip"),
        ("job-3", "apply"),
        ("job-4", "not_sure"),
    ]:
        service.press(sm, opener, job_id, label)  # type: ignore[arg-type]

    a = service.current_agreement(sm)
    assert (a.decided, a.agreed, a.missed_apply) == (3, 2, 1)
    text = stats_text(a)
    assert "Labels: 4" in text
    assert "Gate agrees on 2 of 3" in text
    assert "Gate rejected 1 of 2 jobs you labeled apply" in text
    assert stats_text(agreement([])) == "No labels yet."


# --- Telegram side with a fake session -------------------------------------------------


def fake_bot() -> tuple[Bot, FakeSession]:
    session = FakeSession()
    return Bot("42:TEST", session=session), session


async def test_sender_sends_alerts_and_cards_once(
    db: tuple[str, sessionmaker[Session]], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, sm = db
    monkeypatch.setattr("job_triage.bot.app.SEND_PAUSE_S", 0)
    gated(sm, url, {"job-1": "apply", "job-2": "unclear"})
    with sm() as s:
        raise_alert(s, "budget", "LLM budget reached")
    bot, session = fake_bot()

    assert await send_pending(bot, OWNER, sm) == 3
    assert await send_pending(bot, OWNER, sm) == 0  # everything marked sent

    texts = [getattr(c, "text", "") for c in session.calls]
    assert texts[0] == "🚨 LLM budget reached"
    assert all(getattr(c, "chat_id", None) == OWNER for c in session.calls)
    with sm() as s:
        assert s.scalars(select(AlertRow.sent_at)).one() is not None


def update_from(chat_id: int, text: str) -> Update:
    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=datetime.now(UTC),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=chat_id, is_bot=False, first_name="x"),
            text=text,
        ),
    )


async def test_only_owner_gets_answers(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    dp = build_dispatcher(OWNER, sm, service.graph_opener(url, sm), service.prepare_opener(url, sm))
    bot, session = fake_bot()

    await dp.feed_update(bot, update_from(999, "/stats"))
    assert session.calls == []  # a stranger gets nothing

    await dp.feed_update(bot, update_from(OWNER, "/stats"))
    assert [getattr(c, "text", "") for c in session.calls] == ["No labels yet."]
