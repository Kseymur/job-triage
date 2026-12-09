from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from evals.gate import disagreements, report
from job_triage.bot import service
from job_triage.labels import LabeledJob, agreement, latest_labels
from tests.helpers import gated, verdict


def lj(n: int, label: str, gate: str | None) -> LabeledJob:
    return LabeledJob(
        job_id=f"job-{n}",
        title=f"Job {n}",
        company="Acme",
        url=f"https://t.me/chan/{n}",
        label=label,
        gate_decision=gate,
        gate_reason=f"reason {n}",
    )


# 10 apply labels: 7 gate apply, 2 unclear, 1 reject; 4 skip: 1 gate apply, 3 reject;
# 2 not_sure (excluded from the metrics).
LABELED = (
    [lj(i, "apply", "apply") for i in range(7)]
    + [lj(7, "apply", "unclear"), lj(8, "apply", "unclear"), lj(9, "apply", "reject")]
    + [lj(10, "skip", "apply")]
    + [lj(i, "skip", "reject") for i in (11, 12, 13)]
    + [lj(14, "not_sure", "apply"), lj(15, "not_sure", "reject")]
)


def test_metrics() -> None:
    m = agreement(LABELED)
    assert m.labeled_apply == 10
    assert m.gate_apply == 8  # not_sure is not counted
    assert m.precision == pytest.approx(7 / 8)
    assert m.recall_strict == pytest.approx(7 / 10)
    assert m.recall_reaches_user == pytest.approx(9 / 10)


def test_metrics_without_labels() -> None:
    m = agreement([])
    assert (m.precision, m.recall_strict, m.recall_reaches_user) == (None, None, None)
    assert "n/a" in report([], "empty")


def test_report_has_counts_and_acceptance() -> None:
    versioned = [replace(j, gate_version="gate-v1 / nano") for j in LABELED[:10]] + LABELED[10:]
    text = report(versioned, "test set")
    assert "Dataset: test set (16 labeled jobs)" in text
    assert "Gate prompt / model: gate-v1 / nano x10, unknown x6" in text
    assert "(7 of 8)" in text and "(9 of 10)" in text
    assert "Acceptance: MET" in text  # 90% >= 90%


def test_acceptance_not_met() -> None:
    worse = [*LABELED, lj(20, "apply", "reject")]
    assert "Acceptance: NOT MET" in report(worse, "test set")


def test_disagreements_most_costly_first() -> None:
    picked = disagreements(LABELED)
    pairs = [(j.label, j.gate_decision) for j in picked]
    assert pairs == [
        ("apply", "reject"),
        ("skip", "apply"),
        ("apply", "unclear"),
        ("apply", "unclear"),
    ]


def test_end_to_end_from_bot_presses(db: tuple[str, sessionmaker[Session]]) -> None:
    url, sm = db
    gated(sm, url, {"job-1": "apply", "job-2": "reject", "job-3": "unclear"})
    opener = service.graph_opener(url, sm)
    service.press(sm, opener, "job-1", "apply")
    service.press(sm, opener, "job-2", "apply")  # the gate missed this one
    service.press(sm, opener, "job-3", "skip")

    with sm() as s:
        labeled = latest_labels(s)
    m = agreement(labeled)
    assert (m.labeled_apply, m.recall_reaches_user) == (2, 0.5)
    assert "[you: apply, gate: reject]" in report(labeled, "db")


def test_regate_replaces_decisions_and_keeps_db(db: tuple[str, sessionmaker[Session]]) -> None:
    from evals.gate import regate
    from job_triage.db.tables import JobRow

    url, sm = db
    gated(sm, url, {"job-1": "reject", "job-2": "unclear"})
    opener = service.graph_opener(url, sm)
    service.press(sm, opener, "job-1", "apply")
    service.press(sm, opener, "job-2", "apply")
    with sm() as s:
        labeled = latest_labels(s)

    again = regate(sm, labeled, lambda job: verdict("apply"), "gate-v9 / test-model")

    assert agreement(again).recall_strict == 1.0
    assert {j.gate_version for j in again} == {"gate-v9 / test-model"}
    assert [j.label for j in again] == [j.label for j in labeled]
    with sm() as s:
        stored = {r.id: (r.gate_result or {}).get("decision") for r in s.scalars(select(JobRow))}
    assert stored == {"job-1": "reject", "job-2": "unclear"}  # the database is untouched
