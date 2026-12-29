"""Stage 4 number available without a model: does the spine still get its
evidence when the cluster APIs fail transiently?

For every recorded fault, the spine is replayed (evals/replay.py) twice per
policy: clean, and with injected TRANSIENT failures (connection resets) on a
fixed fraction of tool calls and pod listings. A failure is decided by a hash
of (seed, fault, call, attempt), so both policies face the same failures on
the same first attempts. Measured per policy:

- evidence recovered: of the results the clean run got (ok, or a recorded
  PERMANENT/REQUIRES_HUMAN answer), the share the faulty run got identically;
- runs fully recovered: faults where every such result was recovered;
- PERMANENT errors retried: recorded non-TRANSIENT errors that were asked
  for more than once (must be 0: docs/design.md §4).

This is the mechanism half of the recovery rate (docs/design.md §6). The other half,
task success under injected failure, needs a model and the judge.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from agent.errors import ErrorKind, transient
from agent.evidence import EvidenceLog
from agent.loop import Limits
from agent.resilience import Retrier
from agent.spine import PodInfo, Target, run_spine
from agent.tools.base import Tool
from evals.replay import (
    Recording,
    ReplayPicker,
    ReplayTool,
    call_key,
    replay_registry,
    replay_tools,
)

FAILURE_RATE = 0.3
SEED = "stage4"


def _fails(*parts: Any, rate: float) -> bool:
    h = hashlib.sha256(":".join(map(str, parts)).encode()).digest()
    return int.from_bytes(h[:4], "big") / 2**32 < rate


class FlakyTool(Tool):
    """A replayed tool that resets the connection on chosen attempts."""

    def __init__(self, inner: ReplayTool, fault_id: str, rate: float):
        self.inner, self.fault_id, self.rate = inner, fault_id, rate
        self.name, self.Args, self.description = inner.name, inner.Args, inner.description
        self.max_output_tokens, self.keep = inner.max_output_tokens, inner.keep
        self._attempts: dict[str, int] = {}

    def run(self, args: Any) -> str:
        key = call_key(self.name, args.model_dump())
        n = self._attempts[key] = self._attempts.get(key, 0) + 1
        if _fails(SEED, self.fault_id, key, n, rate=self.rate):
            raise transient(f"injected: connection reset by peer (attempt {n})")
        return self.inner.run(args)


class FlakyPicker:
    def __init__(self, inner: ReplayPicker, fault_id: str, rate: float):
        self.inner, self.fault_id, self.rate, self.attempts = inner, fault_id, rate, 0

    def pods(self, target: Target) -> list[PodInfo]:
        self.attempts += 1
        if _fails(SEED, self.fault_id, "pods", self.attempts, rate=self.rate):
            raise transient(f"injected: connection reset by peer (attempt {self.attempts})")
        return self.inner.pods(target)


@dataclass
class PolicyResult:
    expected: int = 0  # results the clean run got
    recovered: int = 0
    runs: int = 0
    runs_full: int = 0
    retries: int = 0
    permanent_retried: int = 0
    permanent_seen: int = 0
    lost: list[str] = field(default_factory=list)  # faults not fully recovered

    @property
    def evidence_rate(self) -> float:
        return self.recovered / self.expected if self.expected else 1.0


def _retrier(limits: Limits) -> Retrier:
    return Retrier(tool_retries=limits.tool_retries, llm_retries=limits.llm_retries, budget=limits.retry_budget,
                   base_s=limits.retry_base_s, max_s=limits.retry_max_s, sleep=lambda s: None)


def _results(log: EvidenceLog) -> dict[str, tuple[bool, str | None, str]]:
    return {call_key(e.tool, e.args): (e.ok, str(e.error_kind) if e.error_kind else None, e.content) for e in log}


def measure(recordings: list[Recording], limits: Limits, rate: float = FAILURE_RATE) -> PolicyResult:
    out = PolicyResult()
    for rec in recordings:
        labels = rec.alert["labels"]

        # Clean replay: what there is to get. Also checks PERMANENT errors are asked for once.
        tools = replay_tools(rec)
        clean = EvidenceLog()
        run_spine(labels, replay_registry(tools), ReplayPicker(rec), clean, _retrier(limits))
        for e in clean:
            if not e.ok and e.error_kind is not ErrorKind.TRANSIENT:
                out.permanent_seen += 1
                if tools[e.tool].calls.count(call_key(e.tool, e.args)) > 1:
                    out.permanent_retried += 1
        want = {k: v for k, v in _results(clean).items() if v[1] != str(ErrorKind.TRANSIENT)}

        # Faulty replay.
        flaky = {n: FlakyTool(t, rec.fault_id, rate) for n, t in replay_tools(rec).items()}
        retry = _retrier(limits)
        faulty = EvidenceLog()
        run_spine(labels, replay_registry(flaky), FlakyPicker(ReplayPicker(rec), rec.fault_id, rate), faulty, retry)
        got = _results(faulty)
        hits = sum(1 for k, v in want.items() if got.get(k) == v)

        out.expected += len(want)
        out.recovered += hits
        out.runs += 1
        out.runs_full += hits == len(want)
        out.retries += retry.used
        if hits < len(want):
            out.lost.append(rec.fault_id)
    return out
