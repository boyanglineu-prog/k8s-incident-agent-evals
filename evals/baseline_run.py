"""Stage 3 numbers from recorded agent runs and their stored verdicts.

Reads faults/recorded/ (the latest --agent record per fault) and
evals/judgments/ (verdicts by evals/judge.py). Makes no API calls: a run with
no stored verdict counts as ungraded, never as pass or fail.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from agent.version import BASELINE_VERSION
from evals.judge import Case, agent_cases, stored
from faults.spec import Fault


@dataclass
class AgentStats:
    faults_run: int = 0
    runs: int = 0
    graded: int = 0
    passed: int = 0
    failed: int = 0
    unknown: int = 0
    pass_all: int = 0  # faults whose every run passed (pass^k)
    faults_fully_graded: int = 0
    benign_runs: int = 0
    benign_false_positive: int = 0  # benign fault, a cause asserted
    tool_calls: list[int] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    walls: list[float] = field(default_factory=list)
    models: set[str] = field(default_factory=set)
    by_fault: dict[str, list[str]] = field(default_factory=dict)
    by_tier: dict[str, list[str]] = field(default_factory=dict)  # easy/medium/hard -> graded verdicts

    @property
    def success_rate(self) -> float | None:
        return self.passed / self.graded if self.graded else None


def agent_stats(faults: list[Fault], version: str = BASELINE_VERSION,
                only: set[str] | None = None) -> AgentStats:
    """One agent version's numbers; `only` restricts them to those fault IDs."""
    st = AgentStats()
    by_fault: dict[str, list[Case]] = {}
    for c in agent_cases(faults, version=version):
        if only is not None and c.fault.id not in only:
            continue
        by_fault.setdefault(c.fault.id, []).append(c)
    for fault_id, cases in sorted(by_fault.items()):
        st.faults_run += 1
        verdicts = []
        for c in cases:
            st.runs += 1
            st.models.add(c.run.get("model") or "?")
            st.tool_calls.append(len(c.run.get("model_calls", [])))
            st.walls.append(c.run.get("wall_s", 0.0))
            if c.run.get("cost_usd") is not None:
                st.costs.append(c.run["cost_usd"])
            if c.fault.fault_class == "benign":
                st.benign_runs += 1
                if c.run["report"]["status"] == "root_cause_found":
                    st.benign_false_positive += 1
            v = stored(c)
            verdicts.append(v.verdict if v and not v.error else "ungraded")
        for v in verdicts:
            if v != "ungraded":
                st.graded += 1
                st.passed += v == "pass"
                st.failed += v == "fail"
                st.unknown += v == "unknown"
        if "ungraded" not in verdicts:
            st.faults_fully_graded += 1
            st.pass_all += all(v == "pass" for v in verdicts)
        st.by_fault[fault_id] = verdicts
        st.by_tier.setdefault(cases[0].fault.difficulty, []).extend(v for v in verdicts if v != "ungraded")
    return st


def p95(values: list[float]) -> float | None:
    if len(values) < 2:
        return values[0] if values else None
    return statistics.quantiles(values, n=20)[-1]
