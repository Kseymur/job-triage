"""Loaders for the user's profile files (`profile/`)."""

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from job_triage.models import FactBank, Language

FACTS_PATH = Path("profile/facts.yaml")
PREFERENCES_PATH = Path("profile/preferences.yaml")
LETTERS_DIR = Path("profile/letters")
STYLE_PATH = Path("profile/letter-style.md")
# The sections of the style guide the letter prompt quotes, instead of keeping a copy.
STYLE_SECTIONS = ("Structure", "Tone and length")


class Seniority(BaseModel):
    include: list[str]
    exclude: list[str]


class Preferences(BaseModel):
    """What they want. Only the fields code reads are typed; the rest is kept as is."""

    model_config = ConfigDict(extra="allow")

    target_roles: list[str]
    seniority: Seniority
    work_format: dict[str, Any]
    excluded_industries: list[str]


def load_preferences(path: Path = PREFERENCES_PATH) -> Preferences:
    with path.open(encoding="utf-8") as f:
        return Preferences.model_validate(yaml.safe_load(f))


def load_facts(path: Path = FACTS_PATH) -> FactBank:
    """The fact bank, validated: unique ids, known roles, statuses and kinds."""
    with path.open(encoding="utf-8") as f:
        return FactBank.model_validate(yaml.safe_load(f))


class ExampleLetter(BaseModel):
    """One of their real letters (`profile/letters/`): a few-shot example for the letter node."""

    language: Language
    target: str  # what kind of role the letter was written for
    text: str


def _front_matter(path: Path) -> tuple[dict[str, Any], str]:
    """A Markdown file that starts with YAML front matter between `---` lines."""
    _, front, body = path.read_text(encoding="utf-8").split("---", 2)
    return yaml.safe_load(front), body


def load_example_letters(folder: Path = LETTERS_DIR) -> list[ExampleLetter]:
    """The user's letters, in file-name order. Each file is front matter (`language`,
    `target`, ...) followed by the letter itself."""
    letters = []
    for path in sorted(folder.glob("*.md")):
        meta, body = _front_matter(path)
        letters.append(
            ExampleLetter(language=meta["language"], target=meta["target"], text=body.strip())
        )
    return letters


class PerLanguage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ru: str
    en: str


class LetterStyle(BaseModel):
    """`profile/letter-style.md`: the front matter is for code, `text` for the prompt."""

    model_config = ConfigDict(extra="forbid")

    greeting: PerLanguage = Field(description="First line of every letter, added by code.")
    closing: PerLanguage = Field(description="Last line of every letter, added by code.")
    other_greetings: dict[Language, list[str]] = Field(
        default_factory=dict,
        description="Greetings the model may copy from their letters; dropped from the body.",
    )
    min_words: int = Field(description="Length of the whole letter, greeting and closing included.")
    max_words: int
    text: str = Field(description="STYLE_SECTIONS of the guide, without their headings.")


def load_letter_style(path: Path = STYLE_PATH) -> LetterStyle:
    meta, body = _front_matter(path)
    sections = re.split(r"^## ", body, flags=re.MULTILINE)
    by_title = {s.split("\n", 1)[0].strip(): s.split("\n", 1)[1].strip() for s in sections[1:]}
    text = "\n\n".join(by_title[title] for title in STYLE_SECTIONS)
    return LetterStyle.model_validate({**meta, "text": text})
