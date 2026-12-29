"""Stage 7: one investigation's cost and latency, from InvestigationResult.to_dict().

The same summary feeds the worker's Prometheus metrics (worker/trace_metrics.py,
graphed by deploy/agent/dashboard.yaml) and the Stage 7 numbers in
evals/run.py, which read it from recorded runs. Nothing here calls anything:
every number is already in the result (wall time, each model call's latency
and tokens, the cost at list price, every tool call).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Trace:
    stop: str
    wall_s: float
    model_s: float  # sum of the model calls' latencies
    model_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None  # None when no price was configured
    # (tool, by, ok) -> calls; by is "spine" or "model"; a rejected model call has ok False
    tool_calls: Counter[tuple[str, str, bool]] = field(default_factory=Counter)

    @property
    def other_s(self) -> float:
        """Wall time not spent waiting for the model: tools, retries, pacing, our code."""
        return max(0.0, self.wall_s - self.model_s)


def trace(result: dict[str, Any]) -> Trace:
    steps = result.get("steps") or []
    usage = result.get("usage") or {}
    calls: Counter[tuple[str, str, bool]] = Counter()
    for e in result.get("evidence") or []:
        calls[(e["tool"], e.get("by", "model"), bool(e.get("ok")))] += 1
    for c in result.get("model_calls") or []:
        if not c.get("valid"):  # rejected before running: no evidence entry
            calls[(c["tool"], "model", False)] += 1
    return Trace(
        stop=result.get("stop", "unknown"),
        wall_s=float(result.get("wall_s") or 0.0),
        model_s=sum(float(s.get("latency_s") or 0.0) for s in steps),
        model_calls=len(steps),
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cost_usd=result.get("cost_usd"),
        tool_calls=calls,
    )
