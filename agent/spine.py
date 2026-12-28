"""The fixed spine: the first steps of every investigation, hardcoded.

Every alert starts the same way: find what it is about, look at it, its events,
its logs, its memory and CPU. Doing that in code instead of asking the model is
cheaper, deterministic and can't go wrong in a creative way (README §8,
"Hardcode the spine"). The model takes over afterwards, starting from this
evidence, and only decides where the investigation branches.

    alert labels ─► target (kind, namespace, name)
                    ├─ describe_resource(target)
                    ├─ list_events(target's namespace, narrowed to the target)
                    ├─ get_pod_logs(worst pod) (+ previous instance if it restarted)
                    ├─ prometheus_query(memory, CPU of those pods, last 1h)
                    └─ context (v2), run even when no pods were found:
                       ├─ list_recent_deploys(namespace)             what changed
                       ├─ list_resources(HPA, ScalingPolicy)         what scales it   (Service, Deployment)
                       └─ list_resources(NetworkPolicy)              what admits traffic (Service)

The context steps are general habits, not fault-specific: v0's failures were
mostly the model stopping at the first symptom without asking what changed,
what scales the workload or what controls traffic to it (BUGS.md).

Every step goes through the ToolRegistry, so each result is numbered evidence
like any model-chosen call. Choosing which pod to read is routing, not
evidence: it reads the API directly and nothing it sees is shown to the model.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from agent.errors import ToolError
from agent.evidence import EvidenceLog
from agent.tools.base import CallOutcome, ToolRegistry
from agent.tools.k8s import K8s

if TYPE_CHECKING:
    from agent.resilience import Retrier

logger = logging.getLogger(__name__)

# Alert label → object kind, most specific first: an alert that names a pod is
# about that pod even if it also names its deployment. These are the labels
# kube-state-metrics and node-exporter alerts carry.
TARGET_LABELS: list[tuple[str, str]] = [
    ("pod", "Pod"),
    ("deployment", "Deployment"),
    ("statefulset", "StatefulSet"),
    ("daemonset", "DaemonSet"),
    ("replicaset", "ReplicaSet"),
    ("horizontalpodautoscaler", "HorizontalPodAutoscaler"),
    ("job_name", "Job"),
    ("node", "Node"),
    # Last: many alerts carry a `service` label naming the scrape target
    # (kube-state-metrics, kubelet), not the object at fault. It is the target
    # only when nothing more specific is named (TargetDown, the patient's
    # PatientService* alerts).
    ("service", "Service"),
]
METRICS_LOOKBACK = "1h"
MAX_PODS_IN_QUERY = 5


@dataclass(frozen=True)
class Target:
    kind: str
    name: str
    namespace: str | None  # None for Node

    def __str__(self) -> str:
        return f"{self.kind} {self.namespace + '/' if self.namespace else ''}{self.name}"


def resolve_target(labels: Mapping[str, str]) -> Target | None:
    """What the alert is about, from its labels; None if it names no object."""
    namespace = labels.get("namespace")
    exporter_pod = is_exporter_pod(labels)
    for label, kind in TARGET_LABELS:
        name = labels.get(label)
        if not name or (label == "pod" and exporter_pod):
            continue
        if kind == "Node":
            return Target(kind, name, None)
        if namespace:
            return Target(kind, name, namespace)
    return None


def is_exporter_pod(labels: Mapping[str, str]) -> bool:
    """True if `pod` is the scraped exporter's own pod, not the object at fault.

    A kube-state-metrics alert about a Deployment or Job carries the exporter's
    pod (`monitoring-kube-state-metrics-<hash>`) next to `deployment`/`job_name`;
    that pod is in another namespace and says nothing about the incident.
    """
    pod, service = labels.get("pod", ""), labels.get("service", "")
    more_specific = any(labels.get(label) for label, _ in TARGET_LABELS[1:-1])
    return bool(service) and pod.startswith(service + "-") and more_specific


@dataclass(frozen=True)
class PodInfo:
    name: str
    ready: bool
    restarts: dict[str, int]  # container name → restart count

    @property
    def total_restarts(self) -> int:
        return sum(self.restarts.values())


class PodPicker(Protocol):
    def pods(self, target: Target) -> list[PodInfo]: ...


@dataclass
class SpineResult:
    target: Target | None
    outcomes: list[CallOutcome] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # why steps were skipped

    @property
    def halted(self) -> bool:
        return any(o.halt for o in self.outcomes)


def run_spine(
    labels: Mapping[str, str],
    registry: ToolRegistry,
    picker: PodPicker,
    evidence: EvidenceLog,
    retry: Retrier | None = None,
) -> SpineResult:
    target = resolve_target(labels)
    result = SpineResult(target)
    if target is None:
        result.notes.append("alert labels name no Kubernetes object; nothing to look at before the model")
        return result
    if target.namespace is not None and target.namespace not in registry.namespaces:
        result.notes.append(f"namespace {target.namespace} is not on the agent's allowlist")
        return result

    def call(tool: str, args: dict) -> CallOutcome:
        out = registry.call(tool, args, evidence, retry)
        result.outcomes.append(out)
        return out

    # 1. the object itself
    describe = {"kind": target.kind, "name": target.name}
    if target.namespace:
        describe["namespace"] = target.namespace
    if call("describe_resource", describe).halt:
        return result

    # 2. its events. Node events live outside the allowlisted namespaces.
    if target.namespace:
        args = {"namespace": target.namespace, "warnings_only": target.kind != "Pod"}
        if target.kind == "Pod":
            args |= {"kind": "Pod", "name": target.name}
        if call("list_events", args).halt:
            return result

    if target.kind == "Node":
        call("prometheus_query", {"query": f'kube_node_status_condition{{node="{target.name}",status="true"}}'})
        return result

    # 3. logs of the worst pod
    try:
        pods = retry.tool(lambda: picker.pods(target))[0] if retry else picker.pods(target)
    except ToolError as e:
        result.notes.append(f"could not list pods for {target}: {e.message}")
        pods = []
    if not pods:
        result.notes.append(f"no pods found for {target}: no logs or pod metrics")
        _context(target, call)
        return result
    worst = min(pods, key=lambda p: (p.ready, -p.total_restarts, p.name))
    container = labels.get("container")
    if container not in worst.restarts:
        container = max(worst.restarts, key=lambda c: worst.restarts[c], default=None)
    log_args = {"namespace": target.namespace, "pod": worst.name, "max_lines": 200}
    if container and len(worst.restarts) > 1:
        log_args["container"] = container
    if call("get_pod_logs", log_args).halt:
        return result
    if (container and worst.restarts.get(container, 0) > 0
            and call("get_pod_logs", log_args | {"previous": True}).halt):
        return result

    # 4. memory and CPU of the pods, per container
    names = sorted(p.name for p in pods)[:MAX_PODS_IN_QUERY]
    selector = f'namespace="{target.namespace}",pod=~"{"|".join(_regex_escape(n) for n in names)}",container!=""'
    for query in (
        f"sum by (pod, container) (container_memory_working_set_bytes{{{selector}}})",
        f"sum by (pod, container) (rate(container_cpu_usage_seconds_total{{{selector}}}[5m]))",
    ):
        if call("prometheus_query", {"query": query, "lookback": METRICS_LOOKBACK}).halt:
            return result
    _context(target, call)
    return result


CONTEXT_AUTOSCALERS = ("HorizontalPodAutoscaler", "ScalingPolicy")  # ScalingPolicy: the platform's own autoscaler CRD


def _context(target: Target, call) -> None:
    """What changed, what scales the workload, what admits traffic to it (agent v2)."""
    ns = target.namespace
    if ns is None:
        return
    steps: list[tuple[str, dict]] = [("list_recent_deploys", {"namespace": ns})]
    if target.kind in ("Service", "Deployment"):
        steps += [("list_resources", {"kind": k, "namespace": ns}) for k in CONTEXT_AUTOSCALERS]
    if target.kind == "Service":
        steps.append(("list_resources", {"kind": "NetworkPolicy", "namespace": ns}))
    for tool, args in steps:
        if call(tool, args).halt:
            return


def _regex_escape(name: str) -> str:
    # Kubernetes names may contain '.', a regex wildcard. In a PromQL string
    # the backslash itself must be escaped too.
    return re.sub(r"\.", r"\\\\.", name)


class K8sPodPicker:
    """Finds the pods behind a target by following its label selector."""

    def __init__(self, k8s: K8s):
        self.k8s = k8s

    def pods(self, target: Target) -> list[PodInfo]:
        k, ns = self.k8s, target.namespace
        if target.kind == "Pod":
            return [_pod_info(k.call(k.core.read_namespaced_pod, target.name, ns))]
        if target.kind == "Service":
            svc = k.call(k.core.read_namespaced_service, target.name, ns)
            selector = ",".join(f"{key}={v}" for key, v in sorted((svc.spec.selector or {}).items()))
            if not selector:
                return []
            pods = k.call(k.core.list_namespaced_pod, ns, label_selector=selector)
            return [_pod_info(p) for p in pods.items]
        if target.kind == "HorizontalPodAutoscaler":
            hpa = k.call(k.autoscaling.read_namespaced_horizontal_pod_autoscaler, target.name, ns)
            ref = hpa.spec.scale_target_ref
            return self.pods(Target(ref.kind, ref.name, ns))
        readers = {
            "Deployment": k.apps.read_namespaced_deployment,
            "StatefulSet": k.apps.read_namespaced_stateful_set,
            "DaemonSet": k.apps.read_namespaced_daemon_set,
            "ReplicaSet": k.apps.read_namespaced_replica_set,
            "Job": k.batch.read_namespaced_job,
        }
        reader = readers.get(target.kind)
        if reader is None:
            return []
        obj = k.call(reader, target.name, ns)
        match = (obj.spec.selector.match_labels or {}) if obj.spec.selector else {}
        if not match:
            return []
        selector = ",".join(f"{key}={value}" for key, value in sorted(match.items()))
        pods = k.call(k.core.list_namespaced_pod, ns, label_selector=selector)
        return [_pod_info(p) for p in pods.items]


def _pod_info(pod) -> PodInfo:
    statuses = (pod.status.container_statuses or []) if pod.status else []
    restarts = {s.name: s.restart_count or 0 for s in statuses}
    if not restarts:  # not started yet: still name the containers
        restarts = {c.name: 0 for c in pod.spec.containers}
    ready = bool(statuses) and all(s.ready for s in statuses)
    return PodInfo(pod.metadata.name, ready, restarts)
