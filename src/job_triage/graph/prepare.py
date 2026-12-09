"""The "prepare" graph for one job: draft_letter → review (pauses for the user) → end.

A second graph next to the "find" graph (`graph/build.py`), with its own thread
(`thread_id = "prepare:<job_id>"`): Apply may come for a job whose find run ended long
ago, and a finished run cannot be continued. The LangGraph basics are explained in
`graph/build.py`; what is specific here:

- `draft_letter` makes the only LLM calls, so it runs in the worker. It stores the
  letter in `applications` (one row per job, replaced on a rerun) and, when the letter
  node's code checks still fail, the failures as `review_reason`.
- `review` pauses with `interrupt()`; the bot resumes it with their decision
  (`ReviewDecision`). The node never calls a model, so the bot can run it:
  - "sent": they applied themselves → SUBMITTED;
  - "decline" → SKIPPED (a later Apply on the digest card queues a new letter);
  - "edit": their corrected text is stored and the run pauses again (the node loops to
    itself, which raises a fresh `interrupt()`);
  - "regenerate": the job goes back to TO_DRAFT and this run ends. The worker then
    starts a new run on the same thread, so the new letter is written in the worker,
    not in the bot. At most MAX_REGENERATIONS per job; after that the press only keeps
    the run waiting.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt
from sqlalchemy.orm import Session, sessionmaker

from job_triage.db.applications import mark_sent, save_draft, set_final, use_regeneration
from job_triage.graph.build import is_waiting, mark_state, thread_config
from job_triage.graph.state import PrepareGraphState, ReviewDecision
from job_triage.models import Job, JobState, LetterDraft

log = structlog.get_logger(__name__)

MAX_REGENERATIONS = 2

type LetterFn = Callable[[Job], LetterDraft]
type PrepareGraph = CompiledStateGraph[PrepareGraphState, Any, PrepareGraphState, PrepareGraphState]


def prepare_thread(job_id: str) -> str:
    return f"prepare:{job_id}"


def build_prepare_graph(
    *,
    letter_fn: LetterFn,
    make_session: sessionmaker[Session],
    checkpointer: BaseCheckpointSaver[Any],
) -> PrepareGraph:
    def mark(job_id: str, state: JobState) -> None:
        mark_state(make_session, job_id, state)

    def draft_letter_node(state: PrepareGraphState) -> PrepareGraphState:
        job = Job.model_validate(state["job"])
        draft = letter_fn(job)
        with make_session() as s:
            save_draft(s, job, draft)
        mark(job.id, JobState.DRAFTED)
        if draft.problems:
            log.warning("letter_needs_attention", job_id=job.id, problems=draft.problems)
        return {"draft": draft.model_dump(mode="json")}

    def review_node(state: PrepareGraphState) -> PrepareGraphState:
        job_id = state["job_id"]
        # Runs again from here on every resume: only idempotent writes before interrupt().
        mark(job_id, JobState.NEEDS_REVIEW)
        decision: ReviewDecision = interrupt({"job_id": job_id, "ask": "review"})
        action = decision["action"]
        log.info("review_decision", job_id=job_id, action=action)
        if action == "sent":
            with make_session() as s:
                mark_sent(s, job_id, datetime.now(UTC).date())
            mark(job_id, JobState.SUBMITTED)
            return {"outcome": "sent"}
        if action == "decline":
            mark(job_id, JobState.SKIPPED)
            return {"outcome": "decline"}
        if action == "regenerate":
            with make_session() as s:
                allowed = use_regeneration(s, job_id, MAX_REGENERATIONS)
            if allowed:
                mark(job_id, JobState.TO_DRAFT)
                return {"outcome": "regenerate"}
            return {"outcome": "wait"}
        with make_session() as s:
            set_final(s, job_id, decision["text"])
        return {"outcome": "wait"}

    def after_review(state: PrepareGraphState) -> str:
        return "review" if state["outcome"] == "wait" else END

    g = StateGraph(PrepareGraphState)
    g.add_node("draft_letter", draft_letter_node)
    g.add_node("review", review_node)
    g.add_edge(START, "draft_letter")
    g.add_edge("draft_letter", "review")
    g.add_conditional_edges("review", after_review, ["review", END])
    return g.compile(checkpointer=checkpointer)


def start_prepare(graph: PrepareGraph, job: Job) -> None:
    """Draft a letter for a TO_DRAFT job and pause at the review. Fresh input starts the
    thread from the beginning, also after an earlier error, a regeneration or a decline."""
    graph.invoke(
        PrepareGraphState(job_id=job.id, job=job.model_dump(mode="json")),
        thread_config(prepare_thread(job.id)),
    )


def resume_review(graph: PrepareGraph, job_id: str, decision: ReviewDecision) -> None:
    """The user's answer on the review card: continues the paused run."""
    graph.invoke(Command(resume=decision), thread_config(prepare_thread(job_id)))


def is_waiting_for_review(graph: PrepareGraph, job_id: str) -> bool:
    return is_waiting(graph, prepare_thread(job_id))
