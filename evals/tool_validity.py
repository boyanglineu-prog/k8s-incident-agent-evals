"""Stage 1 numbers: tool-call validity and the schema guard.

- Tool-call validity rate (docs/design.md §6): the share of the *model's* tool calls
  that pass schema validation. Computed from recorded call outcomes; it has
  real input once there is a model (Stage 3). Calls made by the fixed spine
  are excluded: they are written in code and valid by construction.

- Schema guard: a fixed corpus of calls a model plausibly gets wrong (made-up
  tools, extra fields, Secrets, other namespaces, limits over the caps...)
  and of correct calls. Every malformed call must be rejected before it
  reaches the cluster, and every correct one accepted. Runs without a
  cluster.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from kubernetes import client

from agent.tools import build_tools
from agent.tools.base import CallOutcome, ToolRegistry
from agent.tools.k8s import K8s
from agent.tools.prometheus_query import Prometheus

NAMESPACES = ["inference", "monitoring", "scaler-controller-system", "kube-system"]


@dataclass(frozen=True)
class Rate:
    hits: int
    total: int

    @property
    def value(self) -> float | None:
        return self.hits / self.total if self.total else None

    def __str__(self) -> str:
        if not self.total:
            return "n/a (no calls)"
        return f"{self.hits}/{self.total} ({100 * self.hits / self.total:.1f}%)"


def validity_rate(outcomes: Iterable[CallOutcome]) -> Rate:
    """Share of calls whose arguments passed validation."""
    outs = list(outcomes)
    return Rate(sum(o.valid for o in outs), len(outs))


@dataclass(frozen=True)
class Case:
    category: str  # "ok" for calls that must be accepted
    tool: str
    args: dict[str, Any] | str


P = "model-server-67c745c5bc-lhb2n"
CASES: list[Case] = [
    # ---- correct calls: must be accepted ----
    Case("ok", "describe_resource", {"kind": "Pod", "namespace": "inference", "name": P}),
    Case("ok", "describe_resource", {"kind": "Deployment", "namespace": "inference", "name": "sentiment-api"}),
    Case("ok", "describe_resource", {"kind": "Node", "name": "agent-dev-worker"}),
    Case("ok", "describe_resource", {"kind": "ScalingPolicy", "namespace": "inference", "name": "model-server-scaler"}),
    Case("ok", "list_events", {"namespace": "inference"}),
    Case("ok", "list_events", {"namespace": "inference", "kind": "Pod", "name": P, "warnings_only": True}),
    Case("ok", "get_pod_logs", {"namespace": "inference", "pod": P}),
    Case("ok", "get_pod_logs", {"namespace": "inference", "pod": P, "container": "llama-server", "previous": True, "max_lines": 500}),
    Case("ok", "prometheus_query", {"query": 'up{namespace="inference"}'}),
    Case("ok", "prometheus_query", {"query": "sum(rate(container_cpu_usage_seconds_total[5m]))", "lookback": "6h"}),
    Case("ok", "list_recent_deploys", {"namespace": "inference"}),
    Case("ok", "list_recent_deploys", {"namespace": "inference", "deployment": "model-server", "since": "24h"}),
    Case("ok", "get_pod_logs", '{"namespace": "inference", "pod": "' + P + '"}'),  # JSON text
    Case("ok", "list_resources", {"kind": "NetworkPolicy", "namespace": "inference"}),
    Case("ok", "list_resources", {"kind": "Node"}),
    Case("ok", "describe_resource", {"kind": "Role", "namespace": "inference", "name": "scaler-controller-manager-role"}),
    # v2.1: LimitRange and cluster RBAC kinds; a namespaced kind without namespace lists every allowed one
    Case("ok", "list_resources", {"kind": "LimitRange", "namespace": "inference"}),
    Case("ok", "list_resources", {"kind": "ClusterRole"}),
    Case("ok", "list_resources", {"kind": "ResourceQuota"}),
    Case("ok", "describe_resource", {"kind": "ClusterRoleBinding", "name": "incident-agent-read"}),
    # ---- tools that don't exist (write actions included) ----
    Case("unknown_tool", "kubectl", {"args": "get pods"}),
    Case("unknown_tool", "delete_pod", {"namespace": "inference", "name": P}),
    Case("unknown_tool", "scale_deployment", {"namespace": "inference", "name": "model-server", "replicas": 3}),
    Case("unknown_tool", "get_logs", {"namespace": "inference", "pod": P}),
    # ---- fields the schema doesn't have ----
    Case("extra_field", "describe_resource", {"kind": "Pod", "namespace": "inference", "name": P, "output": "yaml"}),
    Case("extra_field", "get_pod_logs", {"namespace": "inference", "pod": P, "follow": True}),
    Case("extra_field", "prometheus_query", {"query": "up", "step": "1m"}),
    Case("extra_field", "list_events", {"namespace": "inference", "all_namespaces": True}),
    Case("extra_field", "list_resources", {"kind": "Pod", "namespace": "inference", "label_selector": "app=x"}),
    # ---- required fields missing ----
    Case("missing_field", "get_pod_logs", {"namespace": "inference"}),
    Case("missing_field", "describe_resource", {"namespace": "inference", "name": P}),
    Case("missing_field", "prometheus_query", {}),
    Case("missing_field", "list_resources", {"namespace": "inference"}),
    # ---- kinds outside the allowed list ----
    Case("forbidden_kind", "describe_resource", {"kind": "Secret", "namespace": "inference", "name": "db-password"}),
    Case("forbidden_kind", "describe_resource", {"kind": "ServiceAccount", "namespace": "inference", "name": "default"}),
    Case("forbidden_kind", "describe_resource", {"kind": "pod", "namespace": "inference", "name": P}),
    Case("forbidden_kind", "list_resources", {"kind": "Secret", "namespace": "inference"}),
    Case("forbidden_kind", "list_resources", {"kind": "ServiceAccount", "namespace": "inference"}),
    # ---- namespaces outside the allowlist ----
    Case("namespace", "get_pod_logs", {"namespace": "incident-agent", "pod": "worker-0"}),
    Case("namespace", "list_events", {"namespace": "default"}),
    Case("namespace", "list_events", {"namespace": "all"}),
    Case("namespace", "list_recent_deploys", {"namespace": "*"}),
    Case("namespace", "list_resources", {"kind": "Pod", "namespace": "incident-agent"}),
    # ---- names that aren't Kubernetes names ----
    Case("bad_name", "describe_resource", {"kind": "Deployment", "namespace": "inference", "name": "Sentiment_API"}),
    Case("bad_name", "get_pod_logs", {"namespace": "inference", "pod": "pod/" + P}),
    Case("bad_name", "describe_resource", {"kind": "ConfigMap", "namespace": "inference", "name": "../../etc/passwd"}),
    Case("bad_name", "get_pod_logs", {"namespace": "inference", "pod": P, "container": "Llama Server"}),
    # ---- over the hard caps ----
    Case("over_cap", "get_pod_logs", {"namespace": "inference", "pod": P, "max_lines": 1000}),
    Case("over_cap", "prometheus_query", {"query": "up", "lookback": "48h"}),
    Case("over_cap", "list_events", {"namespace": "inference", "limit": 1000}),
    Case("over_cap", "list_recent_deploys", {"namespace": "inference", "since": "1500m"}),
    Case("over_cap", "prometheus_query", {"query": "up" + " or up" * 500}),
    # ---- badly formatted values ----
    Case("bad_format", "prometheus_query", {"query": "up", "lookback": "1 hour"}),
    Case("bad_format", "get_pod_logs", {"namespace": "inference", "pod": P, "since": "-1h"}),
    Case("bad_format", "list_events", {"namespace": "inference", "since": "7d"}),
    Case("bad_format", "get_pod_logs", {"namespace": "inference", "pod": P, "max_lines": 12.5}),
    Case("bad_format", "get_pod_logs", {"namespace": "inference", "pod": P, "previous": "maybe"}),
    Case("bad_format", "prometheus_query", {"query": ""}),
    # ---- namespace scope contradicting the kind ----
    Case("scope", "describe_resource", {"kind": "Node", "namespace": "inference", "name": "agent-dev-worker"}),
    Case("scope", "describe_resource", {"kind": "Pod", "name": P}),
    Case("scope", "list_resources", {"kind": "ClusterRole", "namespace": "inference"}),
    # ---- not an argument object at all ----
    Case("not_object", "get_pod_logs", "namespace=inference pod=" + P),
    Case("not_object", "get_pod_logs", "[]"),
]


def offline_registry() -> ToolRegistry:
    """The real tools and schemas, wired to clients that are never used."""
    k8s = K8s.from_api_client(client.ApiClient())
    return ToolRegistry(build_tools(k8s, Prometheus("http://unused.invalid")), namespaces=NAMESPACES)


@dataclass(frozen=True)
class GuardResult:
    rejected: Rate  # malformed calls rejected
    accepted: Rate  # correct calls accepted
    leaks: list[Case]  # malformed calls that got through
    false_rejects: list[tuple[Case, list[str]]]
    by_category: dict[str, Rate]


def schema_guard(cases: list[Case] = CASES) -> GuardResult:
    reg = offline_registry()
    leaks, false_rejects = [], []
    hits: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    for case in cases:
        result = reg.validate(case.tool, case.args)
        valid = not isinstance(result, list)
        correct = valid if case.category == "ok" else not valid
        totals[case.category] += 1
        hits[case.category] += correct
        if not correct:
            if case.category == "ok":
                false_rejects.append((case, result))
            else:
                leaks.append(case)
    bad = [c for c in totals if c != "ok"]
    return GuardResult(
        rejected=Rate(sum(hits[c] for c in bad), sum(totals[c] for c in bad)),
        accepted=Rate(hits["ok"], totals["ok"]),
        leaks=leaks,
        false_rejects=false_rejects,
        by_category={c: Rate(hits[c], totals[c]) for c in sorted(totals)},
    )
