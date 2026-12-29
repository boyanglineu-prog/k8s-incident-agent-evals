"""Stage 2 numbers: the fault library's size and coverage (docs/design.md §8).

Counts come from faults/library.yaml. "Verified" counts come from the run
records `python -m faults run` writes to faults/recorded/: a fault is verified
when its latest run produced the expected alert and the baseline came back.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

from faults.runner import RECORDED_DIR
from faults.spec import FaultClass, Library, load_library

# docs/design.md §5 classes; "benign" (negatives) is counted separately.
FAULT_CLASSES = [c for c in get_args(FaultClass) if c != "benign"]


@dataclass(frozen=True)
class LibraryStats:
    size: int
    negatives: int
    by_class: dict[str, int]
    by_tier: dict[str, int]
    classes_covered: int
    verified: list[str]  # latest run produced the alert and restored the baseline
    failed: list[str]  # latest run did not
    never_run: list[str]


def latest_record(fault_id: str, recorded: Path = RECORDED_DIR) -> dict | None:
    runs = sorted((recorded / fault_id).glob("*.json")) if (recorded / fault_id).exists() else []
    return json.loads(runs[-1].read_text()) if runs else None


def library_stats(lib: Library | None = None, recorded: Path = RECORDED_DIR) -> LibraryStats:
    lib = lib or load_library()
    by_class = Counter(f.fault_class for f in lib.faults)
    verified, failed, never = [], [], []
    for f in lib.faults:
        rec = latest_record(f.id, recorded)
        if rec is None:
            never.append(f.id)
        elif rec.get("alert") and rec.get("baseline_restored"):
            verified.append(f.id)
        else:
            failed.append(f.id)
    return LibraryStats(
        size=len(lib.faults),
        negatives=by_class.get("benign", 0),
        by_class={c: by_class.get(c, 0) for c in [*FAULT_CLASSES, "benign"]},
        by_tier={t: sum(f.difficulty == t for f in lib.faults) for t in ("easy", "medium", "hard")},
        classes_covered=sum(1 for c in FAULT_CLASSES if by_class.get(c)),
        verified=verified,
        failed=failed,
        never_run=never,
    )
