"""Gate eval: the gate's decisions against the user's labels from the bot.

    uv run python -m evals.gate                        # labels in the database, + snapshot
    uv run python -m evals.gate --from evals/datasets/gate-2026-11-20.jsonl
    uv run python -m evals.gate --regate               # rerun the current gate prompt on
                                                       # the labeled jobs (costs money)

Rules and reporting format: the `run-evals` skill. `not_sure` labels are left out of the
metrics and shown as their own row. Positive class: `apply`.
- precision = they labeled apply / gate said apply;
- recall (strict) = gate said apply / they labeled apply;
- recall (reaches them) = gate said apply or unclear / they labeled apply. This is the
  acceptance metric (>= 90%): `unclear` asks them, only `reject` loses a job.
Every run against the database freezes the labeled set to evals/datasets/ (git-ignored).
`--regate` compares a changed prompt or model on the same labels: it calls the gate again
for every labeled job but changes neither job states nor stored gate results.
"""

import argparse
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from evals.common import DATASETS, load_snapshot, pct, snapshot
from job_triage.db import get_sessionmaker
from job_triage.db.tables import JobRow
from job_triage.labels import LabeledJob, agreement, latest_labels
from job_triage.models import GATE_DECISIONS, REVIEW_LABELS, GateResult, Job

ACCEPTANCE_RECALL = 0.90


# Most costly first: a job they want that the gate rejected is lost for good.
_DISAGREEMENT_ORDER = [
    ("apply", "reject"),
    ("skip", "apply"),
    ("apply", "unclear"),
    ("skip", "unclear"),
]


def disagreements(labeled: list[LabeledJob], limit: int = 10) -> list[LabeledJob]:
    rank: dict[tuple[str, str | None], int] = {p: i for i, p in enumerate(_DISAGREEMENT_ORDER)}
    picked = [j for j in labeled if (j.label, j.gate_decision) in rank]
    return sorted(picked, key=lambda j: rank[(j.label, j.gate_decision)])[:limit]


def report(labeled: list[LabeledJob], dataset: str) -> str:
    m = agreement(labeled)
    c = m.confusion
    hit_strict = c[("apply", "apply")]
    hit_reach = hit_strict + c[("apply", "unclear")]
    versions = Counter(j.gate_version or "unknown" for j in labeled)
    lines = [
        f"Dataset: {dataset} ({len(labeled)} labeled jobs)",
        "Gate prompt / model: " + ", ".join(f"{v} x{n}" for v, n in versions.most_common()),
        "",
        f"Precision (apply):        {pct(m.precision)}  ({hit_strict} of {m.gate_apply})",
        f"Recall, strict:           {pct(m.recall_strict)}  ({hit_strict} of {m.labeled_apply})",
        f"Recall, reaches user:     {pct(m.recall_reaches_user)}  "
        f"({hit_reach} of {m.labeled_apply})   <- acceptance, target "
        f">= {ACCEPTANCE_RECALL:.0%}",
    ]
    if m.recall_reaches_user is not None:
        ok = m.recall_reaches_user >= ACCEPTANCE_RECALL
        lines.append(f"Acceptance: {'MET' if ok else 'NOT MET'}")
    lines += [
        "",
        "Confusion (rows: their label, columns: gate)",
        f"{'':12}" + "".join(f"{d:>9}" for d in GATE_DECISIONS),
    ]
    for label in REVIEW_LABELS:
        lines.append(f"{label:12}" + "".join(f"{c[(label, d)]:>9}" for d in GATE_DECISIONS))
    missing = sum(n for (_, d), n in c.items() if d not in GATE_DECISIONS)
    if missing:
        lines.append(f"({missing} labeled jobs have no gate decision and are not counted)")

    worst = disagreements(labeled)
    if worst:
        lines += ["", f"Disagreements ({len(worst)} most informative):"]
        for j in worst:
            lines.append(
                f"- [you: {j.label}, gate: {j.gate_decision}] {j.title} | {j.company or '-'}\n"
                f"  gate: {(j.gate_reason or '')[:200]}\n  {j.url}"
            )
    return "\n".join(lines)


def regate(
    make_session: sessionmaker[Session],
    labeled: list[LabeledJob],
    gate_fn: Callable[[Job], GateResult],
    gate_version: str,
) -> list[LabeledJob]:
    """The user's labels with the decisions of the current gate instead of the stored ones."""
    with make_session() as s:
        rows = s.scalars(select(JobRow).where(JobRow.id.in_([j.job_id for j in labeled])))
        jobs = {r.id: Job.model_validate(r, from_attributes=True) for r in rows}
    out = []
    for j in labeled:
        result = gate_fn(jobs[j.job_id])
        out.append(
            replace(
                j,
                gate_decision=result.decision,
                gate_reason=result.reason,
                gate_version=gate_version,
            )
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="source", type=Path, help="evaluate a frozen snapshot")
    parser.add_argument(
        "--regate", action="store_true", help="rerun the current gate on the labeled jobs"
    )
    args = parser.parse_args()

    sm = get_sessionmaker()
    if args.source:
        labeled, dataset = load_snapshot(LabeledJob, args.source), str(args.source)
    else:
        with sm() as s:
            labeled = latest_labels(s)
        if not labeled:
            raise SystemExit("No labels yet: label jobs in the bot first.")
        path = DATASETS / f"gate-{datetime.now(UTC):%Y-%m-%d}.jsonl"
        snapshot(labeled, path)
        dataset = f"{path} (snapshot of the reviews table)"

    if args.regate:
        # Imported here: only --regate needs the LLM stack.
        from job_triage.llm.gate import PROMPT_VERSION, gate
        from job_triage.llm.gateway import Gateway
        from job_triage.profile import load_preferences
        from job_triage.settings import get_settings

        settings = get_settings()
        gateway, preferences = Gateway(settings, sm), load_preferences()
        version = f"{PROMPT_VERSION} / {settings.llm_model_cheap}"
        labeled = regate(sm, labeled, lambda job: gate(gateway, job, preferences), version)
        path = DATASETS / f"gate-{datetime.now(UTC):%Y-%m-%d}-{PROMPT_VERSION}.jsonl"
        snapshot(labeled, path)
        print(report(labeled, f"{path} (regated)"))
        return

    print(report(labeled, dataset))


if __name__ == "__main__":
    main()
