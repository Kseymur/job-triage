"""Extract node: a Telegram post → zero or more `Job`s (cheap tier).

Code checks after the model (the add-llm-node skill):
- `apply_target` must appear verbatim in the post and match its channel (email parses,
  URL is http(s), @username format); otherwise the channel becomes `unknown`. So the
  model can only point to a contact the post itself contains, never choose one.
- `details_url` (the vacancy's own page, fetched later by `fetch/page.py`) must appear
  verbatim in the post and be http(s); otherwise it is dropped.
- `description` is the post text itself, not model output: nothing paraphrased or added.
"""

import hashlib
import re
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel

from job_triage.llm.gateway import Gateway
from job_triage.llm.prompting import neutralize, render
from job_triage.models import ApplyChannel, Job, SourceItem
from job_triage.normalize import TELEGRAM_USERNAME, company_norm, dedupe_key, detect_language

PROMPT_VERSION = "extract-v1"
MAX_VACANCIES_PER_POST = 10

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_TG_RE = re.compile(rf"^@{TELEGRAM_USERNAME}$")


class ExtractedVacancy(BaseModel):
    title: str
    company: str | None
    apply_channel: Literal["email", "tg_contact", "ats_form", "unknown"]
    apply_target: str | None
    details_url: str | None


class ExtractResult(BaseModel):
    """Model output. No defaults: OpenAI strict structured output needs every field."""

    is_job_post: bool
    reason: str
    # No maxItems in the schema (strict mode is picky about keywords): capped in to_jobs.
    vacancies: list[ExtractedVacancy]


def _is_http_url(value: str) -> bool:
    url = urlparse(value)
    return url.scheme in ("http", "https") and bool(url.netloc)


def _valid_details_url(value: str | None, post_text: str) -> bool:
    return value is not None and value in post_text and _is_http_url(value)


def _valid_target(channel: str, target: str | None, post_text: str) -> bool:
    if not target or target.lower() not in post_text.lower():
        return False
    match channel:
        case "email":
            return bool(_EMAIL_RE.match(target))
        case "tg_contact":
            return bool(_TG_RE.match(target))
        case "ats_form":
            return _is_http_url(target)
    return False


def to_jobs(result: ExtractResult, item: SourceItem, item_id: int | None) -> list[Job]:
    """Jobs from a validated model answer (pure function, tested without a model)."""
    if not result.is_job_post:
        return []
    jobs = []
    for i, v in enumerate(result.vacancies[:MAX_VACANCIES_PER_POST]):
        title = v.title.strip()
        if not title:
            continue
        company = (v.company or "").strip() or None
        channel: ApplyChannel = "unknown"
        target = None
        if _valid_target(v.apply_channel, v.apply_target, item.text):
            channel, target = v.apply_channel, v.apply_target
        external_id = f"{item.external_id}#{i}"
        jobs.append(
            Job(
                id=hashlib.sha256(f"{item.source}:{external_id}".encode()).hexdigest(),
                source=item.source,
                external_id=external_id,
                url=item.url,
                title=title,
                company=company,
                company_norm=company_norm(company) if company else None,
                description=item.text,
                language=detect_language(f"{title}\n{item.text}"),
                apply_channel=channel,
                apply_target=target,
                published_at=item.published_at,
                fetched_at=datetime.now(UTC),
                dedupe_key=dedupe_key(company, title, fallback=external_id),
                source_item_id=item_id,
                details_url=v.details_url if _valid_details_url(v.details_url, item.text) else None,
            )
        )
    return jobs


def extract(gateway: Gateway, item: SourceItem, item_id: int | None = None) -> list[Job]:
    result = gateway.complete(
        node="extract",
        prompt_version=PROMPT_VERSION,
        model_tier="cheap",
        messages=render("extract", post_text=neutralize(item.text)),
        response_model=ExtractResult,
    )
    return to_jobs(result, item, item_id)
