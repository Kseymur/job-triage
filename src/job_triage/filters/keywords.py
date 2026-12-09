"""Keyword filter (stage 1, no LLM).

`config/keywords.yaml` owns the lists and the rules; this module implements them:
- case-insensitive, "ё" normalized to "е" in both text and patterns;
- entries are regular expressions;
- order: title stop -> description stop -> title role -> backend title + AI in description;
- `post_may_have_jobs`: stage 0 on raw Telegram posts, before the extract LLM call.
"""

import re
from pathlib import Path
from typing import Self

import yaml
from pydantic import BaseModel

DEFAULT_PATH = Path("config/keywords.yaml")


class KeywordResult(BaseModel):
    passed: bool
    reason: str
    needs_description_check: bool = False
    """The title matched only `backend_with_ai` and no description was given:
    `passed` stays False until the job is rechecked with its description."""


class TitleRules(BaseModel):
    role_any: list[str]
    backend_with_ai: list[str]
    stop_any: list[str]


class DescriptionRules(BaseModel):
    ai_any: list[str]
    stop_any: list[str]


class KeywordRules(BaseModel):
    title: TitleRules
    description: DescriptionRules


def _normalize(text: str) -> str:
    return text.lower().replace("ё", "е")


class _Patterns:
    def __init__(self, patterns: list[str]) -> None:
        self._compiled = [(p, re.compile(_normalize(p), re.IGNORECASE)) for p in patterns]

    def first_match(self, text: str) -> str | None:
        """The first pattern (as written in the config) that matches normalized text."""
        return next((p for p, rx in self._compiled if rx.search(text)), None)


class KeywordFilter:
    def __init__(self, rules: KeywordRules) -> None:
        self._title_role = _Patterns(rules.title.role_any)
        self._title_backend = _Patterns(rules.title.backend_with_ai)
        self._title_stop = _Patterns(rules.title.stop_any)
        self._desc_ai = _Patterns(rules.description.ai_any)
        self._desc_stop = _Patterns(rules.description.stop_any)

    @classmethod
    def from_yaml(cls, path: Path = DEFAULT_PATH) -> Self:
        with path.open(encoding="utf-8") as f:
            return cls(KeywordRules.model_validate(yaml.safe_load(f)))

    def post_may_have_jobs(self, text: str) -> KeywordResult:
        """Stage 0, before the extract LLM call: does a raw post mention any role or AI
        keyword at all? Stop lists are not applied (a post may hold several vacancies)."""
        t = _normalize(text)
        if p := self._title_role.first_match(t) or self._desc_ai.first_match(t):
            return KeywordResult(passed=True, reason=f"post mentions: {p}")
        return KeywordResult(passed=False, reason="no role or AI keyword in the post")

    def check(self, title: str, description: str | None = None) -> KeywordResult:
        t = _normalize(title)
        d = _normalize(description) if description is not None else None

        if p := self._title_stop.first_match(t):
            return KeywordResult(passed=False, reason=f"title stop: {p}")
        if d is not None and (p := self._desc_stop.first_match(d)):
            return KeywordResult(passed=False, reason=f"description stop: {p}")
        if p := self._title_role.first_match(t):
            return KeywordResult(passed=True, reason=f"title role: {p}")
        if p := self._title_backend.first_match(t):
            if d is None:
                return KeywordResult(
                    passed=False,
                    reason=f"backend title ({p}), description not checked",
                    needs_description_check=True,
                )
            if q := self._desc_ai.first_match(d):
                return KeywordResult(
                    passed=True, reason=f"backend title ({p}) + description AI: {q}"
                )
            return KeywordResult(passed=False, reason=f"backend title ({p}), no AI in description")
        return KeywordResult(passed=False, reason="no role keyword in title")
