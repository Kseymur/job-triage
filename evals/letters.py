"""Letter eval: how much the user changes the drafts before they apply.

    uv run python -m evals.letters                     # applications in the database, + snapshot
    uv run python -m evals.letters --from evals/datasets/letters-2026-12-01.jsonl

Rules and reporting format: the `run-evals` skill. The data are their own decisions on
review cards: an application counts once they pressed Sent, with the draft they were shown
and the text they sent (the same as the draft when they changed nothing).
- edit ratio = words changed / words in the longer of the two texts, from a word-level
  diff. A replaced word counts once; a punctuation or case fix counts as its word.
- acceptance: 20 sent applications with an edit ratio below 30%.
The report also counts drafts that reached them with failed code checks (`review_reason`),
by prompt version: letters the node could not get right even after its retry.
Every run against the database freezes the set to evals/datasets/ (git-ignored: the
letters are personal data).
"""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from evals.common import DATASETS, load_snapshot, pct, snapshot
from job_triage.db import get_sessionmaker
from job_triage.db.tables import ApplicationRow, LlmCallRow

MAX_EDIT_RATIO = 0.30
ACCEPTANCE_COUNT = 20
MOST_EDITED = 5
UNKNOWN_VERSION = "unknown"


@dataclass(frozen=True)
class LetterCase:
    """One drafted letter. `final` is None until they pressed Sent."""

    job_id: str
    title: str | None
    company: str | None
    draft: str
    final: str | None
    version: str  # "prompt version / model" of the letter node's last call for the job
    review_reason: str | None
    regenerations: int

    @property
    def sent(self) -> bool:
        return self.final is not None


type Opcode = tuple[str, int, int, int, int]


def _opcodes(draft: str, final: str) -> tuple[list[str], list[str], list[Opcode]]:
    a, b = draft.split(), final.split()
    return a, b, list(SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes())


def edit_ratio(draft: str, final: str) -> float:
    """Share of words they changed: 0.0 = sent as drafted, 1.0 = rewritten entirely."""
    a, b, opcodes = _opcodes(draft, final)
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in opcodes if tag != "equal")
    return changed / max(len(a), len(b), 1)


def word_diff(draft: str, final: str) -> str:
    """The final text with their changes marked: [-removed-] and {+added+}."""
    a, b, opcodes = _opcodes(draft, final)
    out = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            out.append(" ".join(a[i1:i2]))
            continue
        if i2 > i1:
            out.append(f"[-{' '.join(a[i1:i2])}-]")
        if j2 > j1:
            out.append(f"{{+{' '.join(b[j1:j2])}+}}")
    return " ".join(out)


def load_cases(session: Session) -> list[LetterCase]:
    """Every pipeline application with a letter; `final` only for the ones they sent."""
    versions: dict[str, str] = {}
    calls = session.execute(
        select(LlmCallRow.job_id, LlmCallRow.prompt_version, LlmCallRow.model)
        .where(LlmCallRow.node == "cover_letter", LlmCallRow.job_id.is_not(None))
        .order_by(LlmCallRow.id)
    )
    for job_id, prompt_version, model in calls:
        versions[job_id or ""] = f"{prompt_version} / {model}"  # the last call wins
    rows = session.scalars(
        select(ApplicationRow)
        .where(ApplicationRow.source == "pipeline", ApplicationRow.letter_draft.is_not(None))
        .order_by(ApplicationRow.id)
    )
    return [
        LetterCase(
            job_id=r.job_id or "",
            title=r.title,
            company=r.company,
            draft=r.letter_draft or "",
            final=(r.letter_final or r.letter_draft) if r.applied_on else None,
            version=versions.get(r.job_id or "", UNKNOWN_VERSION),
            review_reason=r.review_reason,
            regenerations=r.regenerations,
        )
        for r in rows
    ]


def report(cases: list[LetterCase], dataset: str) -> str:
    sent = [(c, edit_ratio(c.draft, c.final)) for c in cases if c.final is not None]
    below = [c for c, r in sent if r < MAX_EDIT_RATIO]
    unchanged = [c for c, r in sent if r == 0]
    versions = Counter(c.version for c in cases)
    lines = [
        f"Dataset: {dataset} ({len(cases)} drafted letters, {len(sent)} sent)",
        "Letter prompt / model: " + ", ".join(f"{v} x{n}" for v, n in versions.most_common()),
        "",
    ]
    if sent:
        ratios = sorted(r for _, r in sent)
        median = ratios[len(ratios) // 2]
        lines += [
            f"Edit ratio below {MAX_EDIT_RATIO:.0%}:   {len(below)} of {len(sent)} sent "
            f"({pct(len(below) / len(sent))})   <- acceptance, target {ACCEPTANCE_COUNT} letters",
            f"Sent unchanged:         {len(unchanged)} of {len(sent)}",
            f"Median edit ratio:      {median:.0%}",
        ]
    else:
        lines.append("No sent applications yet: press Sent on review cards first.")
    lines.append(
        f"Acceptance: {'MET' if len(below) >= ACCEPTANCE_COUNT else 'NOT MET'} "
        f"({len(below)} of {ACCEPTANCE_COUNT})"
    )

    lines += ["", "Drafts that reached them with failed code checks, by prompt / model:"]
    for version, total in versions.most_common():
        flagged = sum(1 for c in cases if c.version == version and c.review_reason)
        lines.append(f"  {version}: {flagged} of {total} ({pct(flagged / total)})")
    regenerated = sum(1 for c in cases if c.regenerations)
    lines.append(f"Regenerated at least once: {regenerated} of {len(cases)}")

    worst = sorted((x for x in sent if x[1] > 0), key=lambda x: -x[1])[:MOST_EDITED]
    if worst:
        lines += ["", f"Most edited ({len(worst)}): [-removed-] {{+added+}}"]
        for c, ratio in worst:
            assert c.final is not None
            lines += [
                f"- {ratio:.0%}  {c.title or '-'} | {c.company or '-'}  ({c.version})",
                f"  {word_diff(c.draft, c.final)}",
            ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="source", type=Path, help="evaluate a frozen snapshot")
    args = parser.parse_args()

    if args.source:
        print(report(load_snapshot(LetterCase, args.source), str(args.source)))
        return
    with get_sessionmaker()() as s:
        cases = load_cases(s)
    if not cases:
        raise SystemExit("No drafted letters yet: press Apply on a digest card first.")
    path = DATASETS / f"letters-{datetime.now(UTC):%Y-%m-%d}.jsonl"
    snapshot(cases, path)
    print(report(cases, f"{path} (snapshot of the applications table)"))


if __name__ == "__main__":
    main()
