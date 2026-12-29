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

Stage 4 with a model (AGENT_INJECT_RATE > 0): every tool call and pod listing
fails with an injected TRANSIENT error (connection reset) on a seeded share of
attempts (evals/recovery.py's FlakyTool/FlakyPicker, fresh per run, so every
run faces the same failures on the same first attempts), and each run is done
once per policy in AGENT_POLICIES (default "baseline,robust"). The record's
kind is "agent_injected", so these runs stay out of the Stage 3 numbers; the
judge grades them and evals/run.py reports task success per policy.
"""

from __future__ import annotations

import os
import time
from typing import Any

from agent.config import limits_from
from agent.llm import build_llm
from agent.loop import run_investigation
from agent.resilience import DailyQuota, PacedLLM
from agent.spine import K8sPodPicker
from agent.tools import build_tools
from agent.tools.base import ToolRegistry
from agent.tools.k8s import K8s
from agent.tools.prometheus_query import Prometheus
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

    rate = float(os.environ.get("AGENT_INJECT_RATE", "0") or 0)
    policies = [p.strip() for p in os.environ.get("AGENT_POLICIES", "baseline,robust").split(",")] if rate else [None]
    if rate:
        log(f"agent: injecting TRANSIENT tool failures on {rate:.0%} of attempts; policies {', '.join(policies)}")

    def flaky(fault_id: str):
        """Fresh flaky tools and picker for one run (attempt counters start at 0)."""
        from evals.recovery import FlakyPicker, FlakyTool
        k8s = K8s.from_settings(settings)
        tools = build_tools(k8s, Prometheus(settings.prometheus_url, timeout=settings.request_timeout_s))
        reg = ToolRegistry([FlakyTool(t, fault_id, rate) for t in tools], namespaces=settings.namespaces)
        return reg, FlakyPicker(K8sPodPicker(k8s), fault_id, rate)

    def hook(fault: Fault, alert: dict[str, Any]) -> dict[str, Any]:
        out = []
        plan = [(i, p) for i in range(1, runs + 1) for p in policies]
        for n, (i, policy) in enumerate(plan, 1):
            run_limits = limits if policy is None else limits_from(settings.model_copy(update={"policy": policy}))
            for attempt in range(1, MAX_RERUNS + 2):
                reg, pick = (registry, picker) if policy is None else flaky(fault.id)
                result = run_investigation(as_alertmanager(alert), registry=reg, picker=pick,
                                           llm=llm, limits=run_limits).to_dict()
                throttled = result["stop"] == "llm_error" and "(TRANSIENT)" in result["report"]["summary"]
                if not throttled or attempt > MAX_RERUNS:
                    break
                wait = RERUN_WAIT_S[attempt - 1]
                log(f"agent run {i}: model unavailable ({result['report']['summary'][:80]}...), rerun in {wait}s")
                time.sleep(wait)
            result["harness_attempts"] = attempt
            if policy is not None:
                result["policy"], result["injected_rate"] = policy, rate
            out.append(result)
            top = (result["report"].get("hypotheses") or [{}])[0].get("cause", "")
            u = result["usage"]
            log(f"agent run {n}{'' if policy is None else ' (' + policy + ', injected)'}: {result['stop']}/{result['report']['status']}, "
                f"{len(result['steps'])} turns, {u['input_tokens']}+{u['output_tokens']} tokens, "
                f"{result['wall_s']}s; top: {top[:100]}")
        return {"kind": "agent_injected" if rate else "agent", "version": AGENT_VERSION, "fingerprint": fingerprint(),
                "spine_fingerprint": spine_fingerprint(),
                "model": settings.llm_model, "policy": settings.policy if not rate else ",".join(policies),
                **({"injected_rate": rate} if rate else {}), "runs": out}

    return hook
