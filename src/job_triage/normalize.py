"""Text normalization used for dedupe, history checks and source adapters."""

import re
from typing import Literal

# A Telegram username without "@": 4-32 characters, a letter first, then letters, digits or _.
TELEGRAM_USERNAME = r"[A-Za-z][A-Za-z0-9_]{3,31}"

# Legal forms stripped from company names, compared in lowercase. Order does not matter
# here: the pattern sorts them longest first so "fz-llc" wins over "llc" and "оао" over "ао".
LEGAL_FORMS = (
    "ооо",
    "оао",
    "ао",
    "ип",
    "тоо",
    "too",
    "чк",
    "mchj",
    "fz-llc",
    "llc",
    "ltd.",
    "ltd",
    "inc",
    "gmbh",
    "ag",
)

# Whole words only: a form must not touch a letter, digit or hyphen on either side,
# so "llc" inside "fz-llc" or "ag" inside "agency" stays.
_LEGAL_FORM_RE = re.compile(
    r"(?<![\w-])(?:"
    + "|".join(re.escape(f) for f in sorted(LEGAL_FORMS, key=len, reverse=True))
    + r")(?![\w-])"
)
_QUOTES_RE = re.compile(r"[\"'«»“”„‘’`]")
_SPACES_RE = re.compile(r"\s+")


def company_norm(name: str) -> str:
    """Normalize a company name: lowercase, drop legal forms and quotes, collapse spaces.

    >>> company_norm('ООО «DATAI SERVICES»')
    'datai services'
    """
    s = _QUOTES_RE.sub(" ", name.lower())
    s = _LEGAL_FORM_RE.sub(" ", s)
    return _SPACES_RE.sub(" ", s).strip()


_PUNCT_RE = re.compile(r"[^\w\s+#]")  # keep "c++", "c#"


def title_norm(title: str) -> str:
    """Normalize a job title for dedupe: lowercase, ё -> е, no punctuation, single spaces."""
    s = _PUNCT_RE.sub(" ", title.lower().replace("ё", "е"))
    return _SPACES_RE.sub(" ", s).strip()


def dedupe_key(company: str | None, title: str, fallback: str) -> str:
    """company_norm + normalized title. Without a company, `fallback` (e.g. source:id)
    keeps anonymous postings with the same title apart."""
    norm = company_norm(company) if company else ""
    return f"{norm}|{title_norm(title)}" if norm else f"{fallback}|{title_norm(title)}"


_CYRILLIC_RE = re.compile(r"[а-яё]", re.IGNORECASE)
_LETTER_RE = re.compile(r"[^\W\d_]")


def detect_language(text: str) -> Literal["ru", "en"]:
    """'ru' when at least 30% of letters are Cyrillic, else 'en'.

    Good enough for ru/en postings; English tech terms in Russian text stay below the bar.
    """
    letters = len(_LETTER_RE.findall(text))
    if letters == 0:
        return "en"
    return "ru" if len(_CYRILLIC_RE.findall(text)) / letters >= 0.3 else "en"
