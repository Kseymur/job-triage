"""The find graph with a real Postgres checkpointer and a fake gate (no LLM)."""

from typing import Any

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from job_triage.db.jobs import store_new_jobs
from job_triage.db.tables import JobRow
from job_triage.graph.build import (
    build_graph,
    is_waiting,
    postgres_checkpointer,
    resume_gate,
)
from job_triage.llm.gateway import BudgetExceededError, LLMUnavailableError
from job_triage.models import JobState, PageResult
from job_triage.worker import run_graphs
from tests.conftest import alembic_config
from tests.helpers import KF, FakeFetch, FakeGate, graph_factory, make_job


def states(sm: sessionmaker[Session]) -> dict[str, str]:
    with sm() as s:
        return dict(s.execute(select(JobRow.id, JobRow.state)).all())


def gate_result(sm: sessionmaker[Session], job_id: str) -> dict[str, Any] | None:
    with sm() as s:
        row = s.get(JobRow, job_id)
        assert row is not None
        return row.gate_result


def test_routes_by_keywords_and_gate(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    jobs = [make_job(1), make_job(2), make_job(3, title="Junior QA Engineer"), make_job(4)]
    with sm() as s:
        store_new_jobs(s, jobs)
    gate_fn = FakeGate({"job-1": "apply", "job-2": "reject", "job-4": "unclear"})

    with graph_factory(url, sm, gate_fn)() as graph:
        assert run_graphs(sm, graph) == 4

    assert states(sm) == {
        "job-1": JobState.SHORTLISTED,
        "job-2": JobState.REJECTED,
        "job-3": JobState.FILTERED_OUT,
        "job-4": JobState.ASK_GATE,
    }
    assert "job-3" not in gate_fn.calls  # keywords drop it before any LLM call
    stored = gate_result(sm, "job-1")
    assert stored is not None and stored["decision"] == "apply"
    assert "gate_version" not in stored  # none given in this test


def test_gate_version_is_stored(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    with sm() as s:
        store_new_jobs(s, [make_job(1)])
    with postgres_checkpointer(url) as cp:
        graph = build_graph(
            keyword_filter=KF,
            gate_fn=FakeGate({"job-1": "apply"}),
            fetch_page=FakeFetch(),
            make_session=sm,
            checkpointer=cp,
            gate_version="gate-v3 / nano",
        )
        run_graphs(sm, graph)
    stored = gate_result(sm, "job-1")
    assert stored is not None and stored["gate_version"] == "gate-v3 / nano"


@pytest.mark.parametrize(("answer", "final"), [("apply", "SHORTLISTED"), ("skip", "REJECTED")])
def test_unclear_pauses_and_resumes(
    db: tuple[str, sessionmaker[Session]], answer: str, final: str
) -> None:
    url, sm = db
    with sm() as s:
        store_new_jobs(s, [make_job(1)])
    gate_fn = FakeGate({"job-1": "unclear"})
    open_graph = graph_factory(url, sm, gate_fn)

    # Worker process: the run stops at interrupt().
    with open_graph() as graph:
        run_graphs(sm, graph)
        assert is_waiting(graph, "job-1")
    assert states(sm)["job-1"] == JobState.ASK_GATE

    # Bot process, later: a new graph and checkpointer resume the saved run.
    with open_graph() as graph:
        resume_gate(graph, "job-1", answer)  # type: ignore[arg-type]
        assert not is_waiting(graph, "job-1")

    assert states(sm)["job-1"] == final
    assert gate_fn.calls == ["job-1"]  # resuming does not call the gate again


def test_waiting_jobs_are_not_rerun(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    with sm() as s:
        store_new_jobs(s, [make_job(1)])
    gate_fn = FakeGate({"job-1": "unclear"})
    with graph_factory(url, sm, gate_fn)() as graph:
        run_graphs(sm, graph)
        assert run_graphs(sm, graph) == 0  # ASK_GATE waits for the user
    assert gate_fn.calls == ["job-1"]


@pytest.mark.parametrize(
    "pause", [BudgetExceededError("daily"), LLMUnavailableError("gate: Timeout")]
)
def test_pause_keeps_job_and_retries_next_cycle(
    db: tuple[str, sessionmaker[Session]], pause: Exception
) -> None:
    url, sm = db
    with sm() as s:
        store_new_jobs(s, [make_job(1, day=2), make_job(2, day=1)])
    gate_fn = FakeGate({"job-1": "apply", "job-2": "apply"}, raise_first=pause)
    open_graph = graph_factory(url, sm, gate_fn)

    with open_graph() as graph:
        assert run_graphs(sm, graph) == 0  # freshest (job-1) hits the pause, the cycle stops
    assert states(sm) == {"job-1": JobState.GATE, "job-2": JobState.NEW}

    with open_graph() as graph:
        assert run_graphs(sm, graph) == 2  # job-1 continues from its checkpoint
    assert states(sm) == {"job-1": JobState.SHORTLISTED, "job-2": JobState.SHORTLISTED}
    assert gate_fn.calls == ["job-1", "job-1", "job-2"]


PAGE_URL = "https://acme.example/jobs/1"


def page_columns(sm: sessionmaker[Session], job_id: str) -> tuple[str | None, str | None, bool]:
    with sm() as s:
        row = s.get(JobRow, job_id)
        assert row is not None
        return row.page_status, row.page_text, row.page_fetched_at is not None


def test_linked_page_is_fetched_after_keywords_and_reaches_the_gate(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    with sm() as s:
        store_new_jobs(
            s,
            [
                make_job(1).model_copy(update={"details_url": PAGE_URL}),
                make_job(2),  # the post links no vacancy page
                make_job(3, title="Junior QA Engineer").model_copy(
                    update={"details_url": "https://acme.example/jobs/3"}
                ),
            ],
        )
    gate_fn = FakeGate({"job-1": "reject", "job-2": "apply"})
    fetch = FakeFetch(PageResult(status="ok", text="Only RF citizens.", via="http"))

    with graph_factory(url, sm, gate_fn, fetch)() as graph:
        run_graphs(sm, graph)

    assert fetch.calls == [PAGE_URL]  # not job 2 (no link), not job 3 (dropped by keywords)
    assert dict(zip(gate_fn.calls, gate_fn.seen_pages, strict=True)) == {
        "job-1": "Only RF citizens.",
        "job-2": None,
    }
    assert page_columns(sm, "job-1") == ("ok", "Only RF citizens.", True)
    assert page_columns(sm, "job-2") == (None, None, False)
    assert page_columns(sm, "job-3") == (None, None, False)


def test_failed_fetch_leaves_the_post_and_is_not_repeated(
    db: tuple[str, sessionmaker[Session]],
) -> None:
    url, sm = db
    with sm() as s:
        store_new_jobs(s, [make_job(1).model_copy(update={"details_url": PAGE_URL})])
    gate_fn = FakeGate({"job-1": "apply"}, raise_first=LLMUnavailableError("gate: Timeout"))
    fetch = FakeFetch(PageResult(status="blocked", detail="HTTP 403"))
    open_graph = graph_factory(url, sm, gate_fn, fetch)

    with open_graph() as graph:
        assert run_graphs(sm, graph) == 0  # the gate fails after the fetch
    with open_graph() as graph:
        assert run_graphs(sm, graph) == 1  # the gate is retried, the page is not

    assert fetch.calls == [PAGE_URL]
    assert gate_fn.seen_pages == [None, None]
    assert page_columns(sm, "job-1") == ("blocked", None, True)
    assert states(sm)["job-1"] == JobState.SHORTLISTED


def test_alembic_ignores_checkpoint_tables(db: tuple[str, sessionmaker[Session]]) -> None:
    url, _ = db
    with postgres_checkpointer(url):
        pass  # creates checkpoint* tables
    command.check(alembic_config(url))  # raises if autogenerate wanted any change
