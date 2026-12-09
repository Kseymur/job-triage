"""Shared by the eval scripts: frozen datasets and number formatting.

Snapshots are JSONL files in evals/datasets/ (git-ignored: real job data and letters).
"""

import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

DATASETS = Path("evals/datasets")


def snapshot(rows: Sequence[Any], path: Path) -> None:
    """Freeze dataclass rows to a JSONL file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")


def load_snapshot[T](row_type: type[T], path: Path) -> list[T]:
    with path.open(encoding="utf-8") as f:
        return [row_type(**json.loads(line)) for line in f if line.strip()]


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0%}"
