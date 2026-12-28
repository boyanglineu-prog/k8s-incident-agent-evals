"""Run the agent's fixed spine on a captured alert, while the fault is live.

Plugged into run_fault()'s investigate hook by `python -m faults run --spine`.
It uses the agent's own code and its read-only identity (impersonation), so
the recorded evidence is exactly what the agent would start from. No model is
involved; the evidence is saved in the run record for scoring later (Stage 5:
does it cover the fault's required_evidence?) and for CI replay (Stage 6).
"""

from __future__ import annotations

import os
import time
from typing import Any

from agent.config import AgentSettings
from agent.evidence import EvidenceLog
from agent.spine import K8sPodPicker, run_spine
from agent.tools import build_tools
from agent.tools.base import ToolRegistry
from agent.tools.k8s import K8s
from agent.tools.prometheus_query import Prometheus
from agent.version import spine_fingerprint
from faults.cluster import CONTEXT
from faults.runner import log
from faults.spec import Fault

AGENT_IDENTITY = "system:serviceaccount:incident-agent:incident-agent"


def agent_settings(prometheus_url: str | None = None, **overrides: Any) -> AgentSettings:
    """AGENT_* settings (model, policy) with the harness's cluster access: the
    kind context, as the agent's read-only identity."""
    return AgentSettings(
        kube_context=CONTEXT,
        kube_impersonate=AGENT_IDENTITY,
        prometheus_url=prometheus_url or os.environ.get("AGENT_PROMETHEUS_URL", "http://127.0.0.1:19090"),
        **overrides,
    )


def agent_tools(settings: AgentSettings) -> tuple[ToolRegistry, K8sPodPicker]:
    k8s = K8s.from_settings(settings)
    registry = ToolRegistry(
        build_tools(k8s, Prometheus(settings.prometheus_url, timeout=settings.request_timeout_s)),
        namespaces=settings.namespaces,
    )
    return registry, K8sPodPicker(k8s)


def make_spine_hook(prometheus_url: str | None = None):
    registry, picker = agent_tools(agent_settings(prometheus_url))

    def hook(fault: Fault, alert: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        evidence = EvidenceLog()
        try:
            result = run_spine(alert.get("labels", {}), registry, picker, evidence)
        except Exception as e:  # noqa: BLE001 - never let the recording step break the fault run
            log(f"spine failed: {type(e).__name__}: {e}")
            return {"kind": "spine", "error": f"{type(e).__name__}: {e}"}
        log(f"spine: {result.target} -> {len(result.outcomes)} calls"
            + (f" ({'; '.join(result.notes)})" if result.notes else ""))
        return {
            "kind": "spine",
            "spine_fingerprint": spine_fingerprint(),
            "target": str(result.target) if result.target else None,
            "notes": result.notes,
            "halted": result.halted,
            "seconds": round(time.monotonic() - started, 2),
            "evidence": [
                {"id": e.id, "tool": e.tool, "args": e.args, "ok": e.ok, "truncated": e.truncated,
                 "error_kind": str(e.error_kind) if e.error_kind else None, "content": e.content}
                for e in evidence
            ],
        }

    return hook
