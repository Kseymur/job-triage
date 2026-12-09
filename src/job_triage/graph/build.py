"""The "find" graph for one job: keyword_filter → fetch_page → gate → (unclear →
ask_gate) → end.

How LangGraph works here, briefly:
- `StateGraph` wires nodes (plain functions: state in, partial state update out) with
  edges. `compile(checkpointer=...)` returns a runnable graph that saves the state after
  every node to Postgres under `thread_id` (= job_id).
- `interrupt(payload)` in `ask_gate` stops the run and saves it. Later, possibly days
  later and from another process (the bot), `invoke(Command(resume="apply"), config)`
  continues it: `interrupt` then returns "apply". On resume LangGraph re-runs the
  interrupted node from its start, so `ask_gate` makes no LLM call and only does
  idempotent writes before `interrupt`.
- If a node raises (budget reached, network error), the last checkpoint stays; calling
  `invoke(None, config)` re-runs that node.

`fetch_page` reads the vacancy's own page when the post links one (`fetch/page.py`). It
never raises and runs once: its result is checkpointed, so a gate that fails afterwards
is retried without fetching again.

Each node mirrors its outcome into `jobs.state` (`docs/design.md#flow-and-state-graph`).
The graph ends at SHORTLISTED or REJECTED; drafting is the "prepare" graph.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from job_triage.db.jobs import set_page, set_state
from job_triage.filters.keywords import KeywordFilter
from job_triage.graph.state import HumanDecision, JobGraphState
from job_triage.models import GateResult, Job, JobState, PageResult

log = structlog.get_logger(__name__)

type GateFn = Callable[[Job], GateResult]
type FetchPageFn = Callable[[str], PageResult]
type Graph = CompiledStateGraph[JobGraphState, Any, JobGraphState, JobGraphState]


def thread_config(thread_id: str) -> RunnableConfig:
    """The find graph's thread is the job id; the prepare graph's is `prepare:<job id>`."""
    return {"configurable": {"thread_id": thread_id}}


def is_waiting(graph: CompiledStateGraph[Any, Any, Any, Any], thread_id: str) -> bool:
    """The run on this thread is paused at `interrupt()`."""
    return bool(graph.get_state(thread_config(thread_id)).interrupts)


def mark_state(
    make_session: sessionmaker[Session],
    job_id: str,
    state: JobState,
    gate_result: dict[str, Any] | None = None,
) -> None:
    """Mirror a node's outcome into `jobs.state`."""
    with make_session() as s:
        set_state(s, job_id, state, gate_result)
    log.info("job_state", job_id=job_id, state=state)


def build_graph(
    *,
    keyword_filter: KeywordFilter,
    gate_fn: GateFn,
    fetch_page: FetchPageFn,
    make_session: sessionmaker[Session],
    checkpointer: BaseCheckpointSaver[Any],
    gate_version: str | None = None,
) -> Graph:
    """`gate_version` (prompt version / model) is stored with every gate result, so
    evals know which prompt made each stored decision."""

    def mark(job_id: str, state: JobState, gate_result: dict[str, Any] | None = None) -> None:
        mark_state(make_session, job_id, state, gate_result)

    def keyword_filter_node(state: JobGraphState) -> JobGraphState:
        job = Job.model_validate(state["job"])
        result = keyword_filter.check(job.title, job.description)
        mark(job.id, JobState.GATE if result.passed else JobState.FILTERED_OUT)
        return {"keyword": result.model_dump(mode="json")}

    def fetch_page_node(state: JobGraphState) -> JobGraphState:
        job = Job.model_validate(state["job"])
        if not job.details_url:
            return {}
        result = fetch_page(job.details_url)
        fetched_at = datetime.now(UTC)
        with make_session() as s:
            set_page(s, job.id, result, fetched_at)
        log.info(
            "page_fetched",
            job_id=job.id,
            status=result.status,
            via=result.via,
            chars=len(result.text or ""),
            detail=result.detail,
        )
        # The gate reads the job from the graph state, so the page text goes there too.
        fetched = job.model_copy(
            update={
                "page_text": result.text,
                "page_status": result.status,
                "page_fetched_at": fetched_at,
            }
        )
        return {"job": fetched.model_dump(mode="json")}

    def gate_node(state: JobGraphState) -> JobGraphState:
        job = Job.model_validate(state["job"])
        result = gate_fn(job)
        dumped = result.model_dump(mode="json")
        if gate_version:
            dumped["gate_version"] = gate_version
        next_state = {
            "apply": JobState.SHORTLISTED,
            "reject": JobState.REJECTED,
            "unclear": JobState.ASK_GATE,
        }[result.decision]
        mark(job.id, next_state, dumped)
        return {"gate": dumped}

    def ask_gate_node(state: JobGraphState) -> JobGraphState:
        # Pauses here until the bot resumes with "apply" or "skip".
        decision: HumanDecision = interrupt({"job_id": state["job_id"], "ask": "gate"})
        mark(
            state["job_id"],
            JobState.SHORTLISTED if decision == "apply" else JobState.REJECTED,
        )
        return {"human_decision": decision}

    def after_keywords(state: JobGraphState) -> str:
        return "fetch_page" if state["keyword"]["passed"] else END

    def after_gate(state: JobGraphState) -> str:
        return "ask_gate" if state["gate"]["decision"] == "unclear" else END

    g = StateGraph(JobGraphState)
    g.add_node("keyword_filter", keyword_filter_node)
    g.add_node("fetch_page", fetch_page_node)
    g.add_node("gate", gate_node)
    g.add_node("ask_gate", ask_gate_node)
    g.add_edge(START, "keyword_filter")
    g.add_conditional_edges("keyword_filter", after_keywords, ["fetch_page", END])
    g.add_edge("fetch_page", "gate")
    g.add_conditional_edges("gate", after_gate, ["ask_gate", END])
    g.add_edge("ask_gate", END)
    return g.compile(checkpointer=checkpointer)


def run_job(graph: Graph, job: Job, state: JobState) -> None:
    """Start a NEW job's run, or continue one stopped by an error in GATE."""
    config = thread_config(job.id)
    if state == JobState.NEW:
        graph.invoke(JobGraphState(job_id=job.id, job=job.model_dump(mode="json")), config)
    else:
        graph.invoke(None, config)


def resume_gate(graph: Graph, job_id: str, decision: HumanDecision) -> None:
    """The user's answer to an `unclear` gate: continues the paused run."""
    graph.invoke(Command(resume=decision), thread_config(job_id))


@contextmanager
def postgres_checkpointer(database_url: str) -> Iterator[PostgresSaver]:
    """LangGraph's Postgres checkpointer on our database. Its tables (checkpoint*) are
    created by `setup()`, not by Alembic."""
    # psycopg wants a plain postgresql:// URL, SQLAlchemy uses postgresql+psycopg://.
    url = make_url(database_url).set(drivername="postgresql")
    with PostgresSaver.from_conn_string(url.render_as_string(hide_password=False)) as saver:
        saver.setup()
        yield saver
