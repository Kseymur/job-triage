"""State of one job's graph runs: "find" (thread_id = job_id) and "prepare".

Values are plain JSON dicts, not Pydantic objects: the checkpointer stores them in
Postgres as is, and nodes validate them back into models when they need them.
"""

from typing import Literal, TypedDict

type HumanDecision = Literal["apply", "skip"]


class JobGraphState(TypedDict, total=False):
    job_id: str
    job: dict[str, object]  # models.Job, model_dump(mode="json")
    keyword: dict[str, object]  # filters.keywords.KeywordResult
    gate: dict[str, object]  # models.GateResult
    human_decision: HumanDecision


type ReviewAction = Literal["sent", "decline", "regenerate", "edit"]


class ReviewDecision(TypedDict, total=False):
    """The user's answer on a review card; `text` is the corrected letter for "edit"."""

    action: ReviewAction
    text: str


class PrepareGraphState(TypedDict, total=False):
    """State of one job's "prepare" run (thread_id = "prepare:<job_id>")."""

    job_id: str
    job: dict[str, object]  # models.Job
    draft: dict[str, object]  # models.LetterDraft
    # What the review node did with their last answer: "wait" keeps the run paused.
    outcome: Literal["sent", "decline", "regenerate", "wait"]
