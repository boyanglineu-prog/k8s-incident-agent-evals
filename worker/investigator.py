"""Builds the function the worker calls for each job: the agent, wired to the
cluster, Prometheus and the model as configured by AGENT_* settings.

The worker calls run_investigation(), the same function evals/run.py calls
(CLAUDE.md: evals and production share one code path).
"""

from __future__ import annotations

import time
from typing import Any

from agent.config import AgentSettings, limits_from
from agent.evidence import EvidenceLog
from agent.llm import build_llm
from agent.loop import Limits, run_investigation
from agent.resilience import BreakerLLM, CircuitBreaker, Retrier
from agent.spine import K8sPodPicker, run_spine
from agent.tools import build_tools
from agent.tools.base import ToolRegistry
from agent.tools.k8s import K8s
from agent.tools.prometheus_query import Prometheus
from worker.run import Investigator


def agent_alert(stored: dict[str, Any]) -> dict[str, Any]:
    """The alert as ingest stored it (ingest.alerts.Alert) → the Alertmanager
    shape run_investigation() takes."""
    return {
        "status": stored.get("status", "firing"),
        "labels": stored.get("labels", {}),
        "annotations": stored.get("annotations", {}),
        "startsAt": stored.get("starts_at"),
        "fingerprint": stored.get("fingerprint"),
        "generatorURL": stored.get("generator_url", ""),
    }


def build_investigator(
    settings: AgentSettings, *, spine_only: bool = False
) -> Investigator:
    k8s = K8s.from_settings(settings)
    registry = ToolRegistry(
        build_tools(
            k8s, Prometheus(settings.prometheus_url, timeout=settings.request_timeout_s)
        ),
        namespaces=settings.namespaces,
    )
    picker = K8sPodPicker(k8s)
    if spine_only:
        limits = limits_from(settings)
        return lambda stored: _spine_only(agent_alert(stored), registry, picker, limits)

    llm = build_llm(settings)  # raises if no model is configured: no silent fallback
    limits = limits_from(settings)
    if settings.policy == "robust":
        # One breaker per process: all worker threads share the model API's health.
        llm = BreakerLLM(llm, CircuitBreaker())

    def investigate(stored: dict[str, Any]) -> dict[str, Any]:
        return run_investigation(
            agent_alert(stored),
            registry=registry,
            picker=picker,
            llm=llm,
            limits=limits,
        ).to_dict()

    return investigate


def _spine_only(
    alert: dict[str, Any], registry: ToolRegistry, picker: K8sPodPicker, limits: Limits
) -> dict[str, Any]:
    """The fixed spine and no model: evidence, but no diagnosis. Same retry
    policy as a model run (none under the baseline)."""
    started = time.monotonic()
    evidence = EvidenceLog()
    retry = Retrier(
        tool_retries=limits.tool_retries,
        budget=limits.retry_budget,
        base_s=limits.retry_base_s,
        max_s=limits.retry_max_s,
    )
    spine = run_spine(alert.get("labels", {}), registry, picker, evidence, retry)
    return {
        "alert": alert,
        "report": {
            "status": "inconclusive",
            "summary": "spine only: no model configured",
            "hypotheses": [],
        },
        "stop": "spine_only",
        "model": None,
        "wall_s": round(time.monotonic() - started, 2),
        "spine": {
            "target": str(spine.target) if spine.target else None,
            "notes": spine.notes,
            "halted": spine.halted,
        },
        "evidence": [
            {
                "id": e.id,
                "tool": e.tool,
                "args": e.args,
                "ok": e.ok,
                "truncated": e.truncated,
                "error_kind": str(e.error_kind) if e.error_kind else None,
                "content": e.content,
                "attempts": e.attempts,
                "by": "spine",
            }
            for e in evidence
        ],
    }
