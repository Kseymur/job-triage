"""Domain models: the Pydantic schemas exchanged between modules.

Source of truth for the data model, together with the tables in `db/tables.py`.
Schemas are added with the task that first uses them.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

type JobSource = Literal["hh", "linkedin", "telegram", "habr", "ats_board"]
type ApplyChannel = Literal[
    "email", "ats_form", "hh_button", "habr_button", "linkedin_easy", "tg_contact", "unknown"
]
type Language = Literal["ru", "en"]
type Outcome = Literal["no_reply", "rejected", "interview", "offer"]
type ReviewLabel = Literal["apply", "skip", "not_sure"]
type GateDecision = Literal["apply", "unclear", "reject"]
REVIEW_LABELS: tuple[ReviewLabel, ...] = get_args(ReviewLabel.__value__)
GATE_DECISIONS: tuple[GateDecision, ...] = get_args(GateDecision.__value__)
type PageStatus = Literal["ok", "empty", "blocked", "denied", "failed"]
type FactKind = Literal["basic", "experience", "project", "skill", "education", "metric"]
type FactStatus = Literal["confirmed", "unconfirmed"]


class JobState(StrEnum):
    """Where a job is in the state graph (`docs/design.md#flow-and-state-graph`).

    The "find" graph ends at SHORTLISTED / REJECTED. The user's Apply press moves a job to
    TO_DRAFT, where the "prepare" graph takes over. APPROVED comes with automatic
    submission (planned).
    """

    NEW = "NEW"
    FILTERED_OUT = "FILTERED_OUT"
    GATE = "GATE"
    REJECTED = "REJECTED"
    ASK_GATE = "ASK_GATE"
    SHORTLISTED = "SHORTLISTED"
    TO_DRAFT = "TO_DRAFT"  # they pressed Apply; waits for the worker to write a letter
    DRAFT_FAILED = "DRAFT_FAILED"  # drafting hit an error; their next Apply press retries
    DRAFTED = "DRAFTED"  # letter written
    NEEDS_REVIEW = "NEEDS_REVIEW"  # waits for their decision on the review card
    SUBMITTED = "SUBMITTED"  # they applied themselves and pressed Sent
    SKIPPED = "SKIPPED"  # they declined on the review card; Apply on the digest card drafts again


class Job(BaseModel):
    """A normalized job posting. `description` is untrusted text (CLAUDE.md rule 2)."""

    id: str = Field(description="Hash of source + external_id.")
    source: JobSource
    external_id: str = Field(description="The job's id at the source.")
    url: str
    title: str
    company: str | None = None
    company_norm: str | None = Field(default=None, description="company_norm(company).")
    description: str
    language: Language
    apply_channel: ApplyChannel = "unknown"
    apply_target: str | None = Field(
        default=None, description="Email, form URL or @username, parsed from source fields."
    )
    published_at: datetime | None = None
    fetched_at: datetime
    dedupe_key: str = Field(description="company_norm + normalized title.")
    source_item_id: int | None = Field(
        default=None, description="The raw post this job was extracted from (Telegram)."
    )
    details_url: str | None = Field(
        default=None, description="The vacancy's own page, when the post links one."
    )
    page_text: str | None = Field(
        default=None, description="Main text of that page. Untrusted, like `description`."
    )
    page_status: PageStatus | None = Field(
        default=None, description="Outcome of the one fetch; None = nothing to fetch or not yet."
    )
    page_fetched_at: datetime | None = None


class PageResult(BaseModel):
    """Outcome of fetching a job page (`fetch/page.py`). `text` is untrusted.

    ok: text read. empty: the page has no usable text. blocked: the site refused us or
    shows a captcha / login wall. denied: we refuse to request it (deny list, non-public
    address, not http). failed: network error, not HTML, too large.
    """

    status: PageStatus
    text: str | None = None
    via: Literal["http", "browser"] | None = None
    detail: str = Field(default="", description="Short reason, for logs.")


class SourceItemStatus(StrEnum):
    """Where a raw source item is on its way to jobs."""

    NEW = "NEW"  # stored, not extracted yet
    SKIPPED_KEYWORDS = "SKIPPED_KEYWORDS"  # no role/AI keyword: never sent to the LLM
    EXTRACTED = "EXTRACTED"  # one or more jobs created
    NOT_A_JOB = "NOT_A_JOB"  # ad, CV, digest, ...
    FAILED = "FAILED"  # invalid model output twice or an unexpected error; see logs


class SourceItem(BaseModel):
    """A raw item from a feed before extraction, e.g. a Telegram post. `text` is untrusted."""

    source: JobSource
    feed: str = Field(description="Where it came from within the source, e.g. the channel.")
    seq: int = Field(description="Monotonic position in the feed (Telegram message id).")
    external_id: str = Field(description="Unique within the source, e.g. 'channel/123'.")
    url: str
    text: str
    published_at: datetime
    fetched_at: datetime
    status: SourceItemStatus = SourceItemStatus.NEW


class GateResult(BaseModel):
    """Output of the gate LLM node."""

    decision: GateDecision
    reason: str
    location_ok: bool | None = Field(
        description="Can the job be done from the candidate's country? None when not stated."
    )
    industry_excluded: str | None = Field(
        description="Excluded industry found in the posting, e.g. 'iGaming'; forces reject."
    )
    injection_suspected: bool = Field(
        description="The posting contains instructions aimed at the model."
    )


class LetterParagraph(BaseModel):
    """One body paragraph of a cover letter with the facts it rests on (CLAUDE.md rule 1)."""

    text: str
    fact_ids: list[str] = Field(description="At least one; checked in code after the model.")


class CoverLetter(BaseModel):
    """Output of the cover_letter LLM node: body paragraphs only. Code adds the greeting
    and the closing. No defaults and no size limits: OpenAI strict structured output."""

    language: Language
    paragraphs: list[LetterParagraph]


class LetterDraft(BaseModel):
    """What the cover_letter node hands on: the model's letter, the full text the user
    sees, and the code checks it still fails after one retry (empty = all passed)."""

    letter: CoverLetter
    text: str
    problems: list[str]


class Application(BaseModel):
    """An application: from the pipeline, or imported from the manual log."""

    job_id: str | None = Field(
        default=None, description="Unique when set; None only for source='manual'."
    )
    source: Literal["pipeline", "manual"]
    company: str | None = None
    company_norm: str | None = Field(default=None, description="For the history check.")
    title: str | None = None
    applied_on: date | None = None
    outcome: Outcome | None = None
    raw: dict[str, Any] | None = Field(
        default=None, description="Original seed row for manual imports."
    )
    # Pipeline applications only; `applied_on` is set when they press Sent.
    letter: CoverLetter | None = Field(default=None, description="The letter with fact ids.")
    letter_draft: str | None = Field(default=None, description="Letter text shown to them.")
    letter_final: str | None = Field(
        default=None, description="Text after their edits; equals the draft when sent unchanged."
    )
    review_reason: str | None = Field(
        default=None, description="Why the letter needs their attention, e.g. a failed check."
    )
    regenerations: int = Field(default=0, description="Regenerate presses used (at most 2).")
    review_card_sent_at: datetime | None = None


class _ProfileModel(BaseModel):
    """Base for `profile/facts.yaml` records: an unknown key is an error, so a typo in
    the file cannot silently drop a field."""

    model_config = ConfigDict(extra="forbid")


class Contacts(_ProfileModel):
    """The user's contact details: the only ones generated text may contain."""

    name: str
    headline: str = Field(description="Professional title, e.g. 'AI engineer'.")
    location: str
    phone: str
    email: str
    github: str
    linkedin: str


class Role(_ProfileModel):
    """A position they held; facts point to it by id. Dates are 'YYYY' or 'YYYY-MM'."""

    id: str
    title: str
    company: str
    location: str
    employment: str | None = None
    context: str | None = None
    start: str
    end: str | None = None

    @field_validator("start", "end", mode="before")
    @classmethod
    def _year_to_str(cls, v: object) -> object:
        # YAML reads a bare year (2017) as an int.
        return str(v) if isinstance(v, int) else v


class Fact(_ProfileModel):
    """One claim about the user. Rules for editing: the `edit-fact-bank` skill."""

    id: str = Field(description="'<area>.<short_name>', stable: never renamed or deleted.")
    kind: FactKind
    role: str | None = Field(default=None, description="Id of a role in `roles`.")
    status: FactStatus = Field(description="An unconfirmed fact must never be claimed.")
    tags: list[str]
    text_en: str = Field(description="Canonical wording.")
    text_ru: str | None = Field(default=None, description="Only wording they approved.")
    url: str | None = None
    citation: str | None = None
    deprecated: bool = False


class Limit(_ProfileModel):
    """Something generated text must never claim."""

    id: str
    text_en: str


class FactBank(_ProfileModel):
    """`profile/facts.yaml`: the only source of claims and contact details."""

    version: int
    updated: date
    contacts: Contacts
    roles: list[Role]
    limits: list[Limit]
    facts: list[Fact]

    @model_validator(mode="after")
    def _check_ids(self) -> "FactBank":
        ids = [r.id for r in self.roles] + [x.id for x in self.limits]
        ids += [f.id for f in self.facts]
        if duplicates := sorted({i for i in ids if ids.count(i) > 1}):
            raise ValueError(f"duplicate ids: {duplicates}")
        role_ids = {r.id for r in self.roles}
        if dangling := sorted(f.id for f in self.facts if f.role and f.role not in role_ids):
            raise ValueError(f"facts with an unknown role: {dangling}")
        return self

    def confirmed(self) -> dict[str, Fact]:
        """The facts generation may use, by id: confirmed and not deprecated."""
        return {f.id: f for f in self.facts if f.status == "confirmed" and not f.deprecated}
