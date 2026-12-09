"""Builders and fakes shared by the test modules (no network, no LLM)."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import Chat, Message
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from job_triage.bot import service
from job_triage.db.applications import get_application
from job_triage.db.jobs import jobs_to_draft, set_state, store_new_jobs
from job_triage.db.tables import ApplicationRow, JobRow, ReviewRow
from job_triage.filters.keywords import KeywordFilter
from job_triage.graph.build import Graph, build_graph, postgres_checkpointer
from job_triage.graph.prepare import PrepareGraph, build_prepare_graph
from job_triage.llm.cover_letter import render_letter
from job_triage.models import (
    CoverLetter,
    GateResult,
    Job,
    JobState,
    LetterDraft,
    LetterParagraph,
    PageResult,
)
from job_triage.profile import load_letter_style
from job_triage.worker import run_drafts, run_graphs
from tests.conftest import ROOT

STYLE = load_letter_style(ROOT / "profile.example/letter-style.md")


@dataclass
class FakeGateway:
    """Stands in for Gateway in node tests: returns queued objects, records the call."""

    answers: list[BaseModel]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def complete(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def draft(text: str = "I built REST APIs.", problems: list[str] | None = None) -> LetterDraft:
    letter = CoverLetter(
        language="en",
        paragraphs=[LetterParagraph(text=text, fact_ids=["brightlane.api"])],
    )
    return LetterDraft(letter=letter, text=render_letter(letter, STYLE), problems=problems or [])


class FakeLetter:
    """Stands in for the cover_letter node: queued drafts or errors, calls recorded."""

    def __init__(self, *answers: LetterDraft | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[Job] = []

    def __call__(self, job: Job) -> LetterDraft:
        self.calls.append(job)
        answer = self.answers.pop(0) if self.answers else draft()
        if isinstance(answer, Exception):
            raise answer
        return answer


def refuse(job: Job) -> LetterDraft:
    raise AssertionError("the bot must never write a letter")


def opener(
    url: str, sm: sessionmaker[Session], letter_fn: Callable[[Job], LetterDraft]
) -> Callable[[], AbstractContextManager[PrepareGraph]]:
    """A fresh graph + checkpointer per `with`, like separate worker / bot processes."""

    @contextmanager
    def open_graph() -> Iterator[PrepareGraph]:
        with postgres_checkpointer(url) as cp:
            yield build_prepare_graph(letter_fn=letter_fn, make_session=sm, checkpointer=cp)

    return open_graph


def draft_pending(url: str, sm: sessionmaker[Session], letter_fn: FakeLetter) -> int:
    """One worker round."""
    with sm() as s:
        rows = jobs_to_draft(s, 10)
    with opener(url, sm, letter_fn)() as graph:
        return run_drafts(sm, graph, rows)


def state(sm: sessionmaker[Session], job_id: str) -> str:
    with sm() as s:
        row = s.get(JobRow, job_id)
        assert row is not None
        return row.state


def application(sm: sessionmaker[Session], job_id: str = "job-1") -> ApplicationRow:
    with sm() as s:
        row = get_application(s, job_id)
        assert row is not None
        return row


def waiting(url: str, sm: sessionmaker[Session], *numbers: int, **job_fields: Any) -> None:
    """Jobs with a drafted letter, paused at the review."""
    with sm() as s:
        store_new_jobs(
            s,
            [
                make_job(n).model_copy(update={"company_norm": f"company {n}"} | job_fields)
                for n in numbers
            ],
        )
        for n in numbers:
            set_state(s, f"job-{n}", JobState.TO_DRAFT)
    assert draft_pending(url, sm, FakeLetter()) == len(numbers)


def press(
    url: str,
    sm: sessionmaker[Session],
    action: str,
    text: str | None = None,
    job: str = "job-1",
) -> Any:
    return service.review_press(
        sm,
        service.prepare_opener(url, sm),
        job,
        action,  # type: ignore[arg-type]
        text,
    )


def reviews(sm: sessionmaker[Session]) -> list[ReviewRow]:
    with sm() as s:
        return list(s.scalars(select(ReviewRow).order_by(ReviewRow.id)))


OWNER = 1001


def gated(sm: sessionmaker[Session], url: str, decisions: dict[str, str]) -> None:
    """Store jobs 1..n and run them through the graph with the given gate decisions."""
    with sm() as s:
        store_new_jobs(s, [make_job(int(k.split("-")[1])) for k in decisions])
    with graph_factory(url, sm, FakeGate(decisions))() as graph:
        run_graphs(sm, graph)


class FakeSession(BaseSession):
    """Records Bot API calls instead of sending them."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        self.calls.append(method)
        return Message(
            message_id=len(self.calls),
            date=datetime.now(UTC),
            chat=Chat(id=OWNER, type="private"),
            text="ok",
        )

    async def stream_content(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    async def close(self) -> None:
        pass


KF = KeywordFilter.from_yaml(ROOT / "config/keywords.yaml")


def make_job(n: int, title: str = "AI Engineer", day: int = 1) -> Job:
    return Job(
        id=f"job-{n}",
        source="telegram",
        external_id=f"chan/{n}#0",
        url=f"https://t.me/chan/{n}",
        title=title,
        company=f"Company {n}",
        description="Remote, LLM agents, Python.",
        language="en",
        published_at=datetime(2026, 11, day, tzinfo=UTC),
        fetched_at=datetime(2026, 11, 10, tzinfo=UTC),
        dedupe_key=f"company {n}|{title.lower()}",
    )


def verdict(decision: str) -> GateResult:
    return GateResult(
        decision=decision,  # type: ignore[arg-type]
        reason=f"model says {decision}",
        location_ok=None if decision == "unclear" else decision == "apply",
        industry_excluded=None,
        injection_suspected=False,
    )


class FakeGate:
    """Returns a decision per job id; can raise once to simulate a budget pause."""

    def __init__(self, decisions: dict[str, str], raise_first: Exception | None = None) -> None:
        self.decisions = decisions
        self.raise_first = raise_first
        self.calls: list[str] = []
        self.seen_pages: list[str | None] = []

    def __call__(self, job: Job) -> GateResult:
        self.calls.append(job.id)
        self.seen_pages.append(job.page_text)
        if self.raise_first is not None:
            err, self.raise_first = self.raise_first, None
            raise err
        return verdict(self.decisions[job.id])


class FakeFetch:
    """Stands in for PageFetcher.fetch: the same result for every URL, calls recorded."""

    def __init__(self, result: PageResult | None = None) -> None:
        self.result = result or PageResult(status="failed", detail="not expected in this test")
        self.calls: list[str] = []

    def __call__(self, url: str) -> PageResult:
        self.calls.append(url)
        return self.result


def graph_factory(
    url: str,
    sm: sessionmaker[Session],
    gate_fn: Callable[[Job], GateResult],
    fetch_page: Callable[[str], PageResult] | None = None,
) -> Callable[[], AbstractContextManager[Graph]]:
    """A fresh graph + checkpointer per `with`, like separate worker / bot processes."""

    @contextmanager
    def open_graph() -> Iterator[Graph]:
        with postgres_checkpointer(url) as cp:
            yield build_graph(
                keyword_filter=KF,
                gate_fn=gate_fn,
                fetch_page=fetch_page or FakeFetch(),
                make_session=sm,
                checkpointer=cp,
            )

    return open_graph
