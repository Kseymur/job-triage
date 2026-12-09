"""Render prompt files from `llm/prompts/<node>.md` into chat messages.

A prompt file has a static system part (rules, preferences: kept first so prompt caching
works) and, after the `<!-- user -->` line, the user part with the untrusted text inside
delimiters followed by the restated task. `_job.md` is the posting block shared by nodes.
"""

import re
from functools import cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from job_triage.llm.gateway import Message
from job_triage.models import Job

PROMPTS_DIR = Path(__file__).parent / "prompts"
USER_MARKER = "<!-- user -->"
# Delimiter tags used in prompts; untrusted text must not be able to close them.
_DELIMITER_RE = re.compile(r"</?\s*(post|job_posting|job_page)\s*>", re.IGNORECASE)


@cache
def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(PROMPTS_DIR),
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
    )


def neutralize(untrusted: str) -> str:
    """Make untrusted text unable to break out of its delimiter block."""
    return _DELIMITER_RE.sub(lambda m: m.group(0).replace("<", "[").replace(">", "]"), untrusted)


def job_fields(job: Job) -> dict[str, str | None]:
    """The posting's fields for `prompts/_job.md`, neutralized: they are untrusted."""
    return {
        "title": neutralize(job.title),
        "company": neutralize(job.company or "not stated"),
        "description": neutralize(job.description),
        "page_text": neutralize(job.page_text) if job.page_text else None,
    }


def render(node: str, **context: Any) -> list[Message]:
    text = _env().get_template(f"{node}.md").render(**context)
    system, user = text.split(USER_MARKER, 1)
    return [
        {"role": "system", "content": system.strip()},
        {"role": "user", "content": user.strip()},
    ]
