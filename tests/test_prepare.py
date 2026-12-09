"""The prepare graph with a real Postgres checkpointer and a fake letter node (no LLM)."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from job_triage.bot import service
from job_triage.db.applications import get_application
from job_triage.db.jobs import set_state, store_new_jobs
from job_triage.db.tables import AlertRow, ApplicationRow, JobRow
from job_triage.graph.prepare import (
    MAX_REGENERATIONS,
    is_waiting_for_review,
    resume_review,
)
from job_triage.llm.gateway import BudgetExceededError, LLMOutputError, LLMUnavailableError
from job_triage.models import JobState
from tests.helpers import (
    FakeGate,
    FakeLetter,
    application,
    draft,
    draft_pending,
    graph_factory,
    make_job,
    opener,
    refuse,
    state,
)


def queue(sm: sessionmaker[Session], *numbers: int) -> None:
    """Store jobs and put them where an Apply press leaves them."""
    with sm() as s:
        store_new_jobs(s, [make_job(n) for n in numbers])
        for n in numbers:
            set_state(s, f"job-{n}", JobState.TO_DRAFT)


def bot_answers(url: str, sm: sessionmaker[Session], job_id: str, **decision: str) -> bool:
    """The bot process resumes the paused run; returns whether it still waits."""
    with opener(url, sm, refuse)() as graph:
        resume_review(graph, job_id, decision)  # type: ignore[arg-type]
        return is_waiting_for_review(graph, job_id)


def test_queued_job_gets_a_letter_and_waits_for_review(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    queue(sm, 1)
    letters = FakeLetter(draft())

    assert draft_pending(url, sm, letters) == 1

    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    with opener(url, sm, refuse)() as graph:
        assert is_waiting_for_review(graph, "job-1")
    app = application(sm)
    assert (app.source, app.company, app.title) == ("pipeline", "Company 1", "AI Engineer")
    assert app.letter_draft == "Hello!\n\nI built REST APIs.\n\nI'd be glad to talk!"
    assert app.letter is not None
    assert app.letter["paragraphs"][0]["fact_ids"] == ["brightlane.api"]
    assert (app.letter_final, app.review_reason, app.applied_on) == (None, None, None)
    assert (app.regenerations, app.review_card_sent_at) == (0, None)
    assert letters.calls[0].id == "job-1"
    # Nothing left to draft: a second round writes nothing.
    assert draft_pending(url, sm, letters) == 0 and len(letters.calls) == 1


def test_failed_code_checks_reach_the_review_as_a_reason(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    queue(sm, 1)
    problems = ["Paragraph 1 has a number that is not in its facts: 300.", "Too short."]

    draft_pending(url, sm, FakeLetter(draft(problems=problems)))

    assert state(sm, "job-1") == JobState.NEEDS_REVIEW  # still shown to the user, flagged
    assert application(sm).review_reason == " | ".join(problems)


def test_sent_without_edits_keeps_the_draft_as_final(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    queue(sm, 1)
    draft_pending(url, sm, FakeLetter())

    assert not bot_answers(url, sm, "job-1", action="sent")

    assert state(sm, "job-1") == JobState.SUBMITTED
    app = application(sm)
    assert app.letter_final == app.letter_draft
    assert app.applied_on == datetime.now(UTC).date()


def test_edit_is_stored_keeps_waiting_and_is_what_gets_sent(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    queue(sm, 1)
    draft_pending(url, sm, FakeLetter())

    assert bot_answers(url, sm, "job-1", action="edit", text="Hello!\nMy own words.")
    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    assert application(sm).letter_final == "Hello!\nMy own words."
    # The user may correct it again before sending.
    assert bot_answers(url, sm, "job-1", action="edit", text="Hello!\nBetter words.")

    assert not bot_answers(url, sm, "job-1", action="sent")
    app = application(sm)
    assert state(sm, "job-1") == JobState.SUBMITTED
    assert app.letter_final == "Hello!\nBetter words."
    assert app.letter_draft is not None and app.letter_draft.startswith("Hello!\n\nI built")


def test_decline_skips_the_job(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    queue(sm, 1)
    draft_pending(url, sm, FakeLetter())

    assert not bot_answers(url, sm, "job-1", action="decline")

    assert state(sm, "job-1") == JobState.SKIPPED
    assert application(sm).applied_on is None


def test_regenerate_is_written_by_the_worker_at_most_twice(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    queue(sm, 1)
    letters = FakeLetter(draft("First."), draft("Second."), draft("Third."))
    draft_pending(url, sm, letters)
    bot_answers(url, sm, "job-1", action="edit", text="My edit of the first.")
    with sm() as s:  # the bot has sent the review card
        app = get_application(s, "job-1")
        assert app is not None
        app.review_card_sent_at = datetime.now(UTC)
        s.commit()

    for n, text in enumerate(["Second.", "Third."], start=1):
        # The bot only hands the job back (`refuse` would fail if it wrote the letter).
        assert not bot_answers(url, sm, "job-1", action="regenerate")
        assert state(sm, "job-1") == JobState.TO_DRAFT
        assert draft_pending(url, sm, letters) == 1
        app = application(sm)
        assert state(sm, "job-1") == JobState.NEEDS_REVIEW
        assert app.regenerations == n and app.letter_draft is not None and text in app.letter_draft
        # A new draft drops the user's edit of the old one and gets a new review card.
        assert (app.letter_final, app.review_card_sent_at) == (None, None)

    assert MAX_REGENERATIONS == 2
    # A third press changes nothing: the run keeps waiting with the last letter.
    assert bot_answers(url, sm, "job-1", action="regenerate")
    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    assert application(sm).regenerations == 2 and len(letters.calls) == 3
    with sm() as s:
        assert len(s.scalars(select(ApplicationRow)).all()) == 1  # never a second row


@pytest.mark.parametrize("pause", [BudgetExceededError("daily"), LLMUnavailableError("Timeout")])
def test_budget_or_outage_leaves_jobs_queued(
    db: tuple[str, sessionmaker[Session]], pause: Exception
) -> None:
    url, sm = db
    queue(sm, 1, 2)
    letters = FakeLetter(pause)

    assert draft_pending(url, sm, letters) == 0  # the round stops at the first job

    assert {state(sm, "job-1"), state(sm, "job-2")} == {JobState.TO_DRAFT}
    assert len(letters.calls) == 1
    assert draft_pending(url, sm, letters) == 2  # next round: both get letters
    assert {state(sm, "job-1"), state(sm, "job-2")} == {JobState.NEEDS_REVIEW}


def test_broken_job_is_not_retried_until_apply_is_pressed_again(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    queue(sm, 1, 2)
    letters = FakeLetter(LLMOutputError("cover_letter: invalid model output twice"))

    assert draft_pending(url, sm, letters) == 1  # the other job is not held up

    states = {state(sm, "job-1"), state(sm, "job-2")}
    assert states == {JobState.DRAFT_FAILED, JobState.NEEDS_REVIEW}
    failed = "job-1" if state(sm, "job-1") == JobState.DRAFT_FAILED else "job-2"
    with sm() as s:
        alert = s.scalars(select(AlertRow)).one()
    assert alert.key == f"draft:{failed}" and "Press Apply again" in alert.text
    assert draft_pending(url, sm, letters) == 0 and len(letters.calls) == 2  # no paid retries

    # The user's next Apply press queues it again, and this time it works.
    with sm() as s:
        row = s.get(JobRow, failed)
        assert row is not None
        row.gate_result = {"decision": "apply"}
        s.commit()
    result = service.press(sm, service.graph_opener(url, sm), failed, "apply")
    assert result is not None and result.queued
    assert draft_pending(url, sm, letters) == 1
    assert state(sm, failed) == JobState.NEEDS_REVIEW


def test_apply_on_a_gate_rejected_job_is_drafted(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    from job_triage.worker import run_graphs

    with sm() as s:
        store_new_jobs(s, [make_job(1), make_job(2)])
    with graph_factory(url, sm, FakeGate({"job-1": "reject", "job-2": "apply"}))() as graph:
        run_graphs(sm, graph)
    letters = FakeLetter()

    # A gate `apply` alone drafts nothing.
    assert draft_pending(url, sm, letters) == 0
    assert state(sm, "job-2") == JobState.SHORTLISTED

    service.press(sm, service.graph_opener(url, sm), "job-1", "apply")
    assert draft_pending(url, sm, letters) == 1

    assert state(sm, "job-1") == JobState.NEEDS_REVIEW
    assert application(sm).letter_draft is not None
    assert [j.id for j in letters.calls] == ["job-1"]


def test_letter_node_sees_the_page_text(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    with sm() as s:
        job = make_job(1).model_copy(update={"page_text": "Full text.", "page_status": "ok"})
        store_new_jobs(s, [job])
        set_state(s, "job-1", JobState.TO_DRAFT)
    letters = FakeLetter()

    draft_pending(url, sm, letters)

    assert letters.calls[0].page_text == "Full text."
