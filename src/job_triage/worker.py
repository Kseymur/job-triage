"""Worker: collect new posts and run them through the pipeline.

    uv run python -m job_triage.worker --once

Telegram posts go to `source_items`; the extract node turns them into jobs.
Then every NEW job (and any job whose gate run stopped on an error) runs through the
LangGraph pipeline (`graph/build.py`), which also reads the vacancy page a post links.

Without `--once`, APScheduler repeats the cycle every WORKER_INTERVAL_HOURS.

A second, frequent job (every DRAFT_POLL_SECONDS) writes letters for jobs the user pressed
Apply on (`TO_DRAFT`) through the "prepare" graph (`graph/prepare.py`), so a letter
arrives minutes after the press instead of at the next ingest cycle. `--once` does both.
"""

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy.orm import Session, sessionmaker

from job_triage.alerts import raise_alert
from job_triage.db import get_sessionmaker
from job_triage.db.jobs import jobs_to_draft, jobs_to_run, set_state, store_new_jobs
from job_triage.db.source_items import (
    latest_fetched_at,
    max_seq_by_feed,
    new_items,
    set_status,
    store_new_items,
)
from job_triage.db.tables import JobRow
from job_triage.fetch.page import PageFetchConfig, PageFetcher
from job_triage.filters.keywords import KeywordFilter
from job_triage.graph.build import Graph, build_graph, postgres_checkpointer, run_job
from job_triage.graph.prepare import PrepareGraph, build_prepare_graph, start_prepare
from job_triage.llm.cover_letter import cover_letter
from job_triage.llm.extract import extract
from job_triage.llm.gate import PROMPT_VERSION as GATE_PROMPT_VERSION
from job_triage.llm.gate import gate
from job_triage.llm.gateway import (
    BudgetExceededError,
    Gateway,
    LLMConfigError,
    LLMUnavailableError,
)
from job_triage.models import Job, JobState, SourceItemStatus
from job_triage.profile import (
    load_example_letters,
    load_facts,
    load_letter_style,
    load_preferences,
)
from job_triage.settings import Settings, get_settings
from job_triage.sources.base import SourceError
from job_triage.sources.telegram import TelegramReader, load_channels, make_client

log = structlog.get_logger(__name__)

# How far back the first run of a source looks.
FIRST_RUN_DAYS = 7
# No new posts for this long probably means the source is broken.
QUIET_ALERT_AFTER = timedelta(hours=24)
# Posts extracted / jobs run through the graph per cycle at most; the rest waits.
EXTRACT_BATCH = 200
GRAPH_BATCH = 200
# Letters written per drafting round at most.
DRAFT_BATCH = 10


def alert(make_session: sessionmaker[Session], key: str, text: str) -> None:
    """Queue an alert for the bot; never lets an alert failure break the cycle."""
    try:
        with make_session() as s:
            raise_alert(s, key, text)
    except Exception:
        log.exception("alert_failed", key=key)


def pause(
    make_session: sessionmaker[Session],
    logger: structlog.typing.FilteringBoundLogger,
    stage: str,
    e: BudgetExceededError | LLMUnavailableError,
) -> None:
    """Log and alert why a loop stops early; its remaining work stays queued."""
    if isinstance(e, BudgetExceededError):
        logger.warning(f"{stage}_paused_budget")
        alert(make_session, "budget", f"LLM budget reached, work is queued: {e}")
    else:
        logger.warning(f"{stage}_paused_llm_unavailable", error=str(e))
        alert(make_session, "llm_unavailable", f"LLM unavailable, work is queued: {e}")


def build_telegram_reader(settings: Settings) -> TelegramReader:
    if settings.telegram_api_id is None or settings.telegram_api_hash is None:
        raise SourceError("telegram: TELEGRAM_API_ID / TELEGRAM_API_HASH not set")
    api_id, api_hash = settings.telegram_api_id, settings.telegram_api_hash.get_secret_value()
    return TelegramReader(lambda: make_client(settings.telethon_session_path, api_id, api_hash))


def ingest_telegram(
    make_session: sessionmaker[Session],
    reader: TelegramReader,
    channels: list[str],
    first_run_days: int,
) -> int:
    """Store new posts from the channels; returns how many. Errors are logged, not raised."""
    try:
        with make_session() as session:
            cursors = max_seq_by_feed(session, "telegram")
            first_since = datetime.now(UTC) - timedelta(days=first_run_days)
            items = reader.fetch(channels, cursors, first_since)
            stored = store_new_items(session, items)
        log.info("source_done", source="telegram", fetched=len(items), stored=stored)
    except Exception as e:
        log.exception("source_failed", source="telegram")
        alert(make_session, "source:telegram", f"Telegram channels could not be read: {e}")
        return 0
    with make_session() as session:
        last = latest_fetched_at(session, "telegram")
    if last is None or datetime.now(UTC) - last > QUIET_ALERT_AFTER:
        alert(make_session, "quiet:telegram", "No new Telegram posts for 24 h; check the reader.")
    return stored


def extract_new_items(
    make_session: sessionmaker[Session],
    gateway: Gateway,
    keyword_filter: KeywordFilter,
    limit: int = EXTRACT_BATCH,
) -> int:
    """Run the extract node on stored posts; store the jobs. Returns new jobs.

    Posts without any role or AI keyword are skipped before the LLM call (stage 0 in
    config/keywords.yaml). Stops when the LLM budget is reached or the provider is
    unavailable: the remaining posts stay NEW for later.
    """
    created = skipped = 0
    with make_session() as session:
        for item_id, item in new_items(session, limit):
            bound = log.bind(source_item=item.external_id)
            if not keyword_filter.post_may_have_jobs(item.text).passed:
                set_status(session, item_id, SourceItemStatus.SKIPPED_KEYWORDS)
                skipped += 1
                continue
            try:
                jobs = extract(gateway, item, item_id)
            except (BudgetExceededError, LLMUnavailableError) as e:
                pause(make_session, bound, "extract", e)
                break
            except LLMConfigError:
                raise
            except Exception:
                bound.exception("extract_failed")
                set_status(session, item_id, SourceItemStatus.FAILED)
                continue
            created += len(store_new_jobs(session, jobs))
            status = SourceItemStatus.EXTRACTED if jobs else SourceItemStatus.NOT_A_JOB
            set_status(session, item_id, status)
    log.info("extract_done", jobs=created, skipped_by_keywords=skipped)
    return created


def run_graphs(make_session: sessionmaker[Session], graph: Graph, limit: int = GRAPH_BATCH) -> int:
    """Run the graph for NEW jobs and retry jobs stuck in GATE. Returns jobs processed.

    Stops on the LLM budget or when the provider is unavailable: the remaining jobs keep
    their state for the next cycle.
    """
    with make_session() as session:
        rows = jobs_to_run(session, limit)
    done = 0
    for row in rows:
        bound = log.bind(job_id=row.id)
        job = Job.model_validate(row, from_attributes=True)
        try:
            run_job(graph, job, JobState(row.state))
        except (BudgetExceededError, LLMUnavailableError) as e:
            pause(make_session, bound, "graph", e)
            break
        except LLMConfigError:
            raise
        except Exception:
            bound.exception("graph_failed")  # stays in GATE; retried next cycle
            continue
        done += 1
    log.info("graphs_done", jobs=done)
    return done


def run_once(settings: Settings, make_session: Callable[[], sessionmaker[Session]]) -> None:
    sm = make_session()
    try:
        reader = build_telegram_reader(settings)
    except SourceError as e:
        log.exception("source_failed", source="telegram")
        alert(sm, "source:telegram", str(e))
    else:
        ingest_telegram(sm, reader, load_channels(), FIRST_RUN_DAYS)
    gateway = Gateway(settings, sm)
    keyword_filter = KeywordFilter.from_yaml()
    try:
        extract_new_items(sm, gateway, keyword_filter)
    except LLMConfigError as e:
        log.warning("extract_skipped", reason=str(e))

    preferences = load_preferences()
    fetcher = PageFetcher(PageFetchConfig.from_yaml())
    with postgres_checkpointer(settings.database_url) as checkpointer:
        graph = build_graph(
            keyword_filter=keyword_filter,
            gate_fn=lambda job: gate(gateway, job, preferences),
            fetch_page=fetcher.fetch,
            make_session=sm,
            checkpointer=checkpointer,
            gate_version=f"{GATE_PROMPT_VERSION} / {settings.llm_model_cheap}",
        )
        try:
            run_graphs(sm, graph)
        except LLMConfigError as e:
            log.warning("gate_skipped", reason=str(e))


def run_drafts(
    make_session: sessionmaker[Session], graph: PrepareGraph, rows: Sequence[JobRow]
) -> int:
    """Write a letter for each TO_DRAFT job and leave it paused at the review. Returns
    letters written.

    Stops on the LLM budget or when the provider is unavailable: those jobs stay TO_DRAFT
    for a later round. Any other error moves the job to DRAFT_FAILED and alerts, so a
    broken job is not retried (and paid for) every round; their next Apply press retries.
    """
    done = 0
    for row in rows:
        bound = log.bind(job_id=row.id)
        job = Job.model_validate(row, from_attributes=True)
        try:
            start_prepare(graph, job)
        except (BudgetExceededError, LLMUnavailableError) as e:
            pause(make_session, bound, "draft", e)
            break
        except LLMConfigError:
            raise
        except Exception as e:
            bound.exception("draft_failed")
            with make_session() as s:
                set_state(s, row.id, JobState.DRAFT_FAILED)
            alert(
                make_session,
                f"draft:{row.id}",
                f"No letter for {row.title!r}: {type(e).__name__}. Press Apply again to retry.",
            )
            continue
        done += 1
    log.info("drafts_done", letters=done)
    return done


def draft_once(settings: Settings, make_session: Callable[[], sessionmaker[Session]]) -> int:
    """One drafting round. Opens the LLM stack and the checkpointer only when a job waits."""
    sm = make_session()
    with sm() as session:
        rows = jobs_to_draft(session, DRAFT_BATCH)
    if not rows:
        return 0
    gateway = Gateway(settings, sm)
    # Loaded every round: an edit of the fact bank or a new example letter applies at once.
    bank, examples, style = load_facts(), load_example_letters(), load_letter_style()
    with postgres_checkpointer(settings.database_url) as checkpointer:
        graph = build_prepare_graph(
            letter_fn=lambda job: cover_letter(gateway, job, bank, examples, style),
            make_session=sm,
            checkpointer=checkpointer,
        )
        try:
            return run_drafts(sm, graph, rows)
        except LLMConfigError as e:
            log.warning("draft_skipped", reason=str(e))
            return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = parser.parse_args()
    settings = get_settings()
    if args.once:
        run_once(settings, get_sessionmaker)
        draft_once(settings, get_sessionmaker)
        return

    from apscheduler.schedulers.blocking import BlockingScheduler

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(
        run_once,
        "interval",
        hours=settings.worker_interval_hours,
        args=[settings, get_sessionmaker],
        next_run_time=datetime.now(UTC),  # first cycle right away
        max_instances=1,  # never two cycles at once
        coalesce=True,  # after a sleep/outage, run one missed cycle, not all of them
    )
    # The scheduler runs jobs in threads, so letters are written while a long ingest
    # cycle is still going; each job uses its own sessions and checkpointer connection.
    scheduler.add_job(
        draft_once,
        "interval",
        seconds=settings.draft_poll_seconds,
        args=[settings, get_sessionmaker],
        max_instances=1,
        coalesce=True,
    )
    log.info(
        "worker_scheduled",
        every_hours=settings.worker_interval_hours,
        draft_poll_seconds=settings.draft_poll_seconds,
    )
    scheduler.start()


if __name__ == "__main__":
    main()
