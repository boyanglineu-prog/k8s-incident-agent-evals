"""Run the whole agent on a captured alert, while the fault is live.

Plugged into run_fault()'s investigate hook by `python -m faults run --agent`.
It is the Stage 3 / Stage 5 data collection: `runs` independent
investigations of the same live incident (pass^3 needs 3), each with the
model and policy from AGENT_* settings, as the agent's read-only identity.
Every report and trajectory is recorded; the judge grades them later, offline.

Rate limits are the provider's, not the agent's: when a run ends in a
TRANSIENT model error (429, 503, timeout), the harness waits and reruns it,
so the naive baseline policy stays naive (no retries inside the agent) and
quota noise is not scored as agent failure. Reruns are counted in the record.
"""

from __future__ import annotations

import os
import time
from typing import Any

from agent.config import limits_from
from agent.llm import build_llm
from agent.loop import run_investigation
from agent.resilience import DailyQuota, PacedLLM
from agent.version import AGENT_VERSION, fingerprint, spine_fingerprint
from evals.judge import QUOTA_FILE
from faults.runner import log
from faults.spec import Fault
from faults.spine_hook import agent_settings, agent_tools

MAX_RERUNS = 6
RERUN_WAIT_S = (15, 30, 60, 60, 120, 120)


def as_alertmanager(alert: dict[str, Any]) -> dict[str, Any]:
    """A Prometheus /api/v1/alerts entry in the shape Alertmanager's webhook sends."""
    return {"status": "firing", "labels": alert.get("labels", {}),
            "annotations": alert.get("annotations", {}), "startsAt": alert.get("activeAt")}


def make_agent_hook(runs: int = 3, prometheus_url: str | None = None):
    settings = agent_settings(prometheus_url)
    registry, picker = agent_tools(settings)
    # The key is rate-limited: pace the calls and cap the day (a spent cap stops
    # the harness run after the current fault's cleanup).
    llm = PacedLLM(build_llm(settings), min_interval_s=float(os.environ.get("AGENT_MIN_INTERVAL_S", "4")),
                   quota=DailyQuota(QUOTA_FILE, os.environ.get("AGENT_KEY_LABEL", "key1"),
                                    int(os.environ.get("AGENT_DAILY_CAP", "300"))))
    limits = limits_from(settings)
    log(f"agent: model {settings.llm_model}, policy {settings.policy}, {runs} run(s) per fault")

    def hook(fault: Fault, alert: dict[str, Any]) -> dict[str, Any]:
        out = []
        for i in range(1, runs + 1):
            for attempt in range(1, MAX_RERUNS + 2):
                result = run_investigation(as_alertmanager(alert), registry=registry, picker=picker,
                                           llm=llm, limits=limits).to_dict()
                throttled = result["stop"] == "llm_error" and "(TRANSIENT)" in result["report"]["summary"]
                if not throttled or attempt > MAX_RERUNS:
                    break
                wait = RERUN_WAIT_S[attempt - 1]
                log(f"agent run {i}: model unavailable ({result['report']['summary'][:80]}...), rerun in {wait}s")
                time.sleep(wait)
            result["harness_attempts"] = attempt
            out.append(result)
            top = (result["report"].get("hypotheses") or [{}])[0].get("cause", "")
            u = result["usage"]
            log(f"agent run {i}: {result['stop']}/{result['report']['status']}, "
                f"{len(result['steps'])} turns, {u['input_tokens']}+{u['output_tokens']} tokens, "
                f"{result['wall_s']}s; top: {top[:100]}")
        return {"kind": "agent", "version": AGENT_VERSION, "fingerprint": fingerprint(),
                "spine_fingerprint": spine_fingerprint(),
                "model": settings.llm_model, "policy": settings.policy, "runs": out}

    return hook
