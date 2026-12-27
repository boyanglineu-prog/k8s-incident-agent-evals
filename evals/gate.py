"""The regression gate (Stage 6): this run's numbers against the stored baseline.

evals/baseline.json holds the numbers of the last accepted run. It is written
only by `python -m evals.run --update-baseline`, never by hand (CLAUDE.md:
never hand-edit a result number); updating it is a deliberate change that
shows up in the PR diff. A metric regresses when it moves in its bad
direction by more than its tolerance. The numbers gated today are
deterministic, so the tolerance is zero; model-run metrics will need one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

BASELINE = Path(__file__).resolve().parent / "baseline.json"
Better = Literal["higher", "lower"]
EPS = 1e-9


@dataclass(frozen=True)
class Metric:
    value: float
    better: Better
    tolerance: float = 0.0


@dataclass(frozen=True)
class Regression:
    name: str
    was: float
    now: float | None  # None: the metric disappeared

    def __str__(self) -> str:
        now = "missing" if self.now is None else f"{self.now:g}"
        return f"{self.name}: {self.was:g} -> {now}"


def compare(now: dict[str, Metric], baseline: dict[str, Metric]) -> list[Regression]:
    out = []
    for name, base in sorted(baseline.items()):
        cur = now.get(name)
        if cur is None:
            out.append(Regression(name, base.value, None))
            continue
        delta = cur.value - base.value if base.better == "higher" else base.value - cur.value
        if delta < -(base.tolerance + EPS):
            out.append(Regression(name, base.value, cur.value))
    return out


def load(path: Path = BASELINE) -> dict[str, Metric]:
    data = json.loads(path.read_text())
    return {k: Metric(**v) for k, v in data["metrics"].items()}


def save(metrics: dict[str, Metric], path: Path = BASELINE) -> None:
    body = {
        "written_by": "python -m evals.run --update-baseline (do not edit by hand)",
        "metrics": {k: {"value": m.value, "better": m.better, "tolerance": m.tolerance}
                    for k, m in sorted(metrics.items())},
    }
    path.write_text(json.dumps(body, indent=2) + "\n")
