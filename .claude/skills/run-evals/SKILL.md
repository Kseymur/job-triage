---
name: run-evals
description: Use when running, adding or interpreting evals (keyword filter, gate, letter quality), or when turning the user's Telegram decisions into labeled data.
---

# Run evals

Evaluation-driven development: before changing a prompt, model tier or filter, run the relevant eval on the current version and record the numbers; then change one thing; then rerun. One variable at a time. Acceptance thresholds: the constants at the top of each `evals/*.py`.

| What we evaluate | Dataset | Metric | Entry point |
| --- | --- | --- | --- |
| Keyword filter | in-scope titles and negative examples, hand-written in `tests/test_keywords.py` (negatives also listed in `config/keywords.yaml`) | false rejection rate, stop rate on negatives | `uv run pytest tests/test_keywords.py` |
| Gate | jobs labeled in the bot (`apply` / `skip` / `not_sure`), the user's latest label per job | precision for `apply`; recall for `apply` both strict (gate `apply`) and "reaches the user" (gate `apply` or `unclear`: only `reject` loses a job), the latter being the acceptance metric; confusion table | `uv run python -m evals.gate` (`--from <snapshot>` to rerun a frozen set) |
| Letter quality | applications the user marked Sent: `letter_draft` → `letter_final` | edit ratio (words changed / words in the longer text, word-level diff); acceptance: 20 sent with a ratio below 30%. Also drafts with failed code checks by prompt version. LLM-as-judge on `letter-rubric.md` in this folder comes later | `uv run python -m evals.letters` (`--from <snapshot>` to rerun a frozen set) |

## Labeled data

- Gate labels come only from the user's button presses (`reviews` table): `apply`, `skip`, `not_sure`. `not_sure` is excluded from precision/recall and shown as its own row in the confusion table.
- The seed CSV is not a gate dataset: it has no job descriptions. Outcomes in it are not labels of fit.
- Never label on the user's behalf. If an eval needs more labels, ask them to label in the bot.
- Freeze eval sets by snapshotting to `evals/datasets/<name>-<date>.jsonl` (scrub contact details) so numbers are comparable over time. Snapshots are gitignored (real job data): they stay on the user's machine/VPS, so every report names the snapshot file and its row count.

## Reporting

For every eval run, output:
- dataset name/version and size;
- prompt version and model;
- the metric(s) with counts, not only percentages;
- the 5–10 most informative disagreements, quoted briefly, with a hypothesis for each.

## LLM-as-judge hygiene

Fixed rubric, fixed judge model and version, temperature 0, judge prompt versioned in a file next to the judge. Validate the judge against the user's edits/labels before using it as a gate in CI.
