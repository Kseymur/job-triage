"""The user's labels from the bot (`reviews`) and how the gate agrees with them.

Shared by the bot's /stats and the gate eval (the `run-evals` skill owns the rules:
labels come only from their button presses; `not_sure` is kept out of the metrics).
"""

from collections import Counter
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from job_triage.db.tables import JobRow, ReviewRow
from job_triage.models import GATE_DECISIONS, ReviewLabel

DIGEST_LABEL = "digest_label"


def record_label(session: Session, job: JobRow, label: ReviewLabel) -> None:
    """Store a press. The gate's decision at that moment goes into the payload."""
    gate = job.gate_result or {}
    session.add(
        ReviewRow(
            job_id=job.id,
            kind=DIGEST_LABEL,
            label=label,
            payload={"gate_decision": gate.get("decision"), "job_state": job.state},
        )
    )
    session.commit()


@dataclass(frozen=True)
class LabeledJob:
    job_id: str
    title: str
    company: str | None
    url: str
    label: str  # their latest press
    gate_decision: str | None  # apply / reject / unclear
    gate_reason: str | None
    gate_version: str | None = None  # "prompt version / model" of the stored decision


def latest_labels(session: Session) -> list[LabeledJob]:
    """One row per labeled job: their latest label (they may change their mind)."""
    rows = session.execute(
        select(ReviewRow, JobRow)
        .join(JobRow, JobRow.id == ReviewRow.job_id)
        .where(ReviewRow.kind == DIGEST_LABEL)
        .order_by(ReviewRow.id)
    ).all()
    latest: dict[str, tuple[ReviewRow, JobRow]] = {}
    for review, job in rows:
        latest[job.id] = (review, job)
    result = []
    for review, job in latest.values():
        gate: dict[str, Any] = job.gate_result or {}
        result.append(
            LabeledJob(
                job_id=job.id,
                title=job.title,
                company=job.company,
                url=job.url,
                label=review.label,
                gate_decision=gate.get("decision"),
                gate_reason=gate.get("reason"),
                gate_version=gate.get("gate_version"),
            )
        )
    return result


@dataclass(frozen=True)
class Agreement:
    """The gate against their labels. Positive class: `apply`; `not_sure` is not counted."""

    confusion: Counter[tuple[str, str | None]]  # (their label, gate decision)

    def _n(self, label: str, *decisions: str) -> int:
        return sum(self.confusion[(label, d)] for d in decisions)

    @property
    def labels(self) -> Counter[str]:
        """Their labels: apply / skip / not_sure."""
        out: Counter[str] = Counter()
        for (label, _), n in self.confusion.items():
            out[label] += n
        return out

    @property
    def decided(self) -> int:
        """Jobs labeled apply or skip: the ones the metrics use."""
        return self.labels["apply"] + self.labels["skip"]

    @property
    def agreed(self) -> int:
        return self._n("apply", "apply") + self._n("skip", "reject")

    @property
    def missed_apply(self) -> int:
        """Jobs they want that the gate rejected: the costly mistake."""
        return self._n("apply", "reject")

    @property
    def labeled_apply(self) -> int:
        return self._n("apply", *GATE_DECISIONS)

    @property
    def gate_apply(self) -> int:
        return self._n("apply", "apply") + self._n("skip", "apply")

    @property
    def precision(self) -> float | None:
        return self._n("apply", "apply") / self.gate_apply if self.gate_apply else None

    @property
    def recall_strict(self) -> float | None:
        return self._n("apply", "apply") / self.labeled_apply if self.labeled_apply else None

    @property
    def recall_reaches_user(self) -> float | None:
        """Gate apply or unclear: `unclear` asks them, only `reject` loses a job."""
        hit = self._n("apply", "apply", "unclear")
        return hit / self.labeled_apply if self.labeled_apply else None


def agreement(labeled: list[LabeledJob]) -> Agreement:
    return Agreement(Counter((j.label, j.gate_decision) for j in labeled))
