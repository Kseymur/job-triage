"""What the bot does with the database and the graph. Synchronous: the bot calls these
through `asyncio.to_thread`, so the event loop never waits on Postgres or LangGraph."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from job_triage.db.applications import get_application
from job_triage.db.jobs import set_state
from job_triage.db.tables import ApplicationRow, JobRow, ReviewRow
from job_triage.filters.keywords import KeywordFilter
from job_triage.graph.build import (
    Graph,
    build_graph,
    is_waiting,
    postgres_checkpointer,
    resume_gate,
)
from job_triage.graph.prepare import (
    MAX_REGENERATIONS,
    PrepareGraph,
    build_prepare_graph,
    is_waiting_for_review,
    resume_review,
)
from job_triage.graph.state import ReviewAction, ReviewDecision
from job_triage.labels import Agreement, agreement, latest_labels, record_label
from job_triage.models import GateResult, Job, JobState, LetterDraft, PageResult, ReviewLabel

log = structlog.get_logger(__name__)

# An Apply press on a job in one of these states queues a letter (`TO_DRAFT`); on a job
# that is already further along it only records the label.
QUEUE_ON_APPLY = (
    JobState.SHORTLISTED,
    JobState.REJECTED,  # the gate was wrong: they decide
    JobState.ASK_GATE,
    JobState.DRAFT_FAILED,  # drafting hit an error: Apply retries
    JobState.SKIPPED,  # they declined the letter and changed their mind: a new letter
)

# Jobs that get a digest card: everything past the gate (FILTERED_OUT never does). A card
# is always sent before they can press Apply, so later states need none.
CARD_STATES = (JobState.SHORTLISTED, JobState.REJECTED, JobState.ASK_GATE)

type GraphOpener = Callable[[], AbstractContextManager[Graph]]
type PrepareOpener = Callable[[], AbstractContextManager[PrepareGraph]]

REVIEW_DECISION = "review_decision"  # reviews.kind for presses on a review card


def _opener[G](
    database_url: str, build: Callable[[BaseCheckpointSaver[Any]], G]
) -> Callable[[], AbstractContextManager[G]]:
    """Opens a graph with its own checkpointer connection for one resume."""

    @contextmanager
    def open_graph() -> Iterator[G]:
        with postgres_checkpointer(database_url) as cp:
            yield build(cp)

    return open_graph


def graph_opener(database_url: str, make_session: sessionmaker[Session]) -> GraphOpener:
    """The find graph. The bot only resumes paused runs; it never runs the gate or
    fetches pages, so both refuse."""

    def no_gate(job: Job) -> GateResult:
        raise RuntimeError("the bot does not run the gate")

    def no_fetch(url: str) -> PageResult:
        raise RuntimeError("the bot does not fetch pages")

    return _opener(
        database_url,
        lambda cp: build_graph(
            keyword_filter=KeywordFilter.from_yaml(),
            gate_fn=no_gate,
            fetch_page=no_fetch,
            make_session=make_session,
            checkpointer=cp,
        ),
    )


def _job_by_prefix(session: Session, job_prefix: str) -> JobRow | None:
    """Buttons carry a prefix of the job id (Telegram's 64-byte callback limit)."""
    return session.scalars(select(JobRow).where(JobRow.id.startswith(job_prefix))).first()


def unsent_cards(make_session: sessionmaker[Session], limit: int = 20) -> list[JobRow]:
    with make_session() as s:
        return list(
            s.scalars(
                select(JobRow)
                .where(JobRow.state.in_(CARD_STATES), JobRow.card_sent_at.is_(None))
                .order_by(JobRow.published_at.asc().nulls_first())
                .limit(limit)
            )
        )


def mark_card_sent(make_session: sessionmaker[Session], job_id: str) -> None:
    with make_session() as s:
        s.execute(update(JobRow).where(JobRow.id == job_id).values(card_sent_at=datetime.now(UTC)))
        s.commit()


@dataclass(frozen=True)
class PressResult:
    job: JobRow  # after the press (state may have changed)
    resumed: bool
    queued: bool = False  # a letter will be drafted


def press(
    make_session: sessionmaker[Session],
    open_graph: GraphOpener,
    job_prefix: str,
    label: ReviewLabel,
) -> PressResult | None:
    """Record a label; for a job paused at the gate, Apply / Skip resume its graph and
    Not sure keeps it waiting. Apply then queues the job for a letter (the worker drafts
    it), whatever the gate decided. None if the job is unknown."""
    with make_session() as s:
        job = _job_by_prefix(s, job_prefix)
        if job is None:
            return None
        record_label(s, job, label)
        job_id, state = job.id, job.state
    bound = log.bind(job_id=job_id)
    bound.info("label", label=label, state=state)

    resumed = False
    if state == JobState.ASK_GATE and label in ("apply", "skip"):
        with open_graph() as graph:
            if is_waiting(graph, job_id):
                resume_gate(graph, job_id, "apply" if label == "apply" else "skip")
                resumed = True
        bound.info("gate_resumed", decision=label)

    queued = False
    with make_session() as s:
        fresh = s.get(JobRow, job_id)
        assert fresh is not None
        if label == "apply" and fresh.state in QUEUE_ON_APPLY:
            set_state(s, job_id, JobState.TO_DRAFT)
            s.refresh(fresh)
            queued = True
            bound.info("letter_queued")
        return PressResult(job=fresh, resumed=resumed, queued=queued)


def current_agreement(make_session: sessionmaker[Session]) -> Agreement:
    with make_session() as s:
        return agreement(latest_labels(s))


# --- review cards ------------------------------------------------------------------------


def prepare_opener(database_url: str, make_session: sessionmaker[Session]) -> PrepareOpener:
    """The prepare graph. The bot never writes a letter: a regeneration hands the job
    back to the worker, so `letter_fn` refuses."""

    def no_letter(job: Job) -> LetterDraft:
        raise RuntimeError("the bot does not write letters")

    return _opener(
        database_url,
        lambda cp: build_prepare_graph(
            letter_fn=no_letter, make_session=make_session, checkpointer=cp
        ),
    )


@dataclass(frozen=True)
class ReviewCard:
    job: JobRow
    app: ApplicationRow
    earlier: list[ApplicationRow]  # other applications to the same company

    @property
    def letter(self) -> str:
        """The text they would send now: their edit, or the draft."""
        return self.app.letter_final or self.app.letter_draft or ""

    @property
    def regenerations_left(self) -> int:
        return max(0, MAX_REGENERATIONS - self.app.regenerations)


def _earlier_applications(session: Session, job: JobRow) -> list[ApplicationRow]:
    """Applications already made to this company: the manual log and jobs they marked Sent."""
    if not job.company_norm:
        return []
    return list(
        session.scalars(
            select(ApplicationRow)
            .where(
                ApplicationRow.company_norm == job.company_norm,
                ApplicationRow.job_id.is_distinct_from(job.id),
                ApplicationRow.applied_on.is_not(None),
            )
            .order_by(ApplicationRow.applied_on.desc())
            .limit(3)
        )
    )


def _review_card(session: Session, job: JobRow) -> ReviewCard | None:
    app = get_application(session, job.id)
    if app is None:
        return None
    return ReviewCard(job=job, app=app, earlier=_earlier_applications(session, job))


def unsent_reviews(make_session: sessionmaker[Session], limit: int = 10) -> list[ReviewCard]:
    """Letters waiting for the user whose review card has not been sent yet."""
    with make_session() as s:
        jobs = s.scalars(
            select(JobRow)
            .join(ApplicationRow, ApplicationRow.job_id == JobRow.id)
            .where(
                JobRow.state == JobState.NEEDS_REVIEW,
                ApplicationRow.review_card_sent_at.is_(None),
            )
            .order_by(JobRow.updated_at.asc())
            .limit(limit)
        ).all()
        return [card for job in jobs if (card := _review_card(s, job))]


def mark_review_sent(make_session: sessionmaker[Session], job_id: str) -> None:
    with make_session() as s:
        s.execute(
            update(ApplicationRow)
            .where(ApplicationRow.job_id == job_id)
            .values(review_card_sent_at=datetime.now(UTC))
        )
        s.commit()


def review_card(make_session: sessionmaker[Session], job_prefix: str) -> ReviewCard | None:
    with make_session() as s:
        job = _job_by_prefix(s, job_prefix)
        return _review_card(s, job) if job else None


@dataclass(frozen=True)
class ReviewResult:
    status: Literal["done", "not_waiting", "no_regenerations"]
    card: ReviewCard  # after the decision


def review_press(
    make_session: sessionmaker[Session],
    open_prepare: PrepareOpener,
    job_prefix: str,
    action: ReviewAction,
    text: str | None = None,
) -> ReviewResult | None:
    """Apply their decision on a review card: record it in `reviews` and resume the paused
    prepare run. `text` is the corrected letter for "edit". None if the job is unknown;
    a job that is not waiting for review (an old card) is left untouched."""
    before = review_card(make_session, job_prefix)
    if before is None:
        return None
    job_id = before.job.id
    bound = log.bind(job_id=job_id)
    if before.job.state != JobState.NEEDS_REVIEW:
        return ReviewResult("not_waiting", before)
    if action == "regenerate" and before.regenerations_left == 0:
        return ReviewResult("no_regenerations", before)

    decision: ReviewDecision = {"action": action}
    payload: dict[str, object] = {"regenerations": before.app.regenerations}
    if action == "edit":
        decision["text"] = text or ""
    with open_prepare() as graph:
        if not is_waiting_for_review(graph, job_id):
            return ReviewResult("not_waiting", before)
        with make_session() as s:
            s.add(ReviewRow(job_id=job_id, kind=REVIEW_DECISION, label=action, payload=payload))
            s.commit()
        resume_review(graph, job_id, decision)
    bound.info("review_press", action=action)

    after = review_card(make_session, job_id)
    assert after is not None
    return ReviewResult("done", after)
