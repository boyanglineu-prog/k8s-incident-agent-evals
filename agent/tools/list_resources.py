"""list_resources: the objects of one kind in a namespace, one line each (like `kubectl get`).

describe_resource needs an exact name. Without this tool the agent cannot see
an object whose name it doesn't know (which NetworkPolicies select a pod, which
Roles exist), so it guessed names or never looked: the v0 baseline missed
netpol-ingress-001 every time this way. Added in agent v1.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import PrivateAttr, ValidationInfo, model_validator

from agent.errors import ToolError
from agent.tools.base import Tool, ToolArgs
from agent.tools.describe_resource import CLUSTER_SCOPED, SCALING_POLICY, Kind
from agent.tools.fields import NAMESPACES_CONTEXT_KEY, Namespace
from agent.tools.k8s import K8s, not_found_hint

MAX_ITEMS = 100


class ListArgs(ToolArgs):
    kind: Kind
    namespace: Namespace | None = None
    # v2.1: a namespaced kind without a namespace lists every allowed namespace (v2's
    # model sent namespace null for ResourceQuota and PVC, and was refused). The
    # allowlist comes from the registry's validation context, like Namespace's check.
    _all_namespaces: tuple[str, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _scope(self, info: ValidationInfo) -> ListArgs:
        if self.kind in CLUSTER_SCOPED and self.namespace is not None:
            raise ValueError(f"{self.kind} is cluster-scoped: omit namespace")
        if self.kind not in CLUSTER_SCOPED and self.namespace is None:
            allowed = (info.context or {}).get(NAMESPACES_CONTEXT_KEY)
            if not allowed:
                raise ValueError(f"{self.kind} needs a namespace")
            self._all_namespaces = tuple(sorted(allowed))
        return self


class ListResources(Tool):
    name = "list_resources"
    description = (
        "List every object of one kind in a namespace, one line each with a short status "
        "(like `kubectl get <kind> -n <namespace>`). Use it to find objects you don't know "
        "the name of (which NetworkPolicies, ConfigMaps, Roles or RoleBindings exist), then "
        "describe_resource the ones that matter. Omit namespace to list a kind across every "
        "namespace you can see. Node, ClusterRole and ClusterRoleBinding are cluster-scoped: "
        "omit namespace for them."
    )
    Args = ListArgs
    max_output_tokens = 2000
    keep = "head"

    def __init__(self, k8s: K8s):
        self.k8s = k8s
        k = k8s
        self._listers: dict[str, Callable[[str | None], Any]] = {
            "Pod": lambda ns: k.call(k.core.list_namespaced_pod, ns),
            "Deployment": lambda ns: k.call(k.apps.list_namespaced_deployment, ns),
            "ReplicaSet": lambda ns: k.call(k.apps.list_namespaced_replica_set, ns),
            "StatefulSet": lambda ns: k.call(k.apps.list_namespaced_stateful_set, ns),
            "DaemonSet": lambda ns: k.call(k.apps.list_namespaced_daemon_set, ns),
            "Service": lambda ns: k.call(k.core.list_namespaced_service, ns),
            "ConfigMap": lambda ns: k.call(k.core.list_namespaced_config_map, ns),
            "PersistentVolumeClaim": lambda ns: k.call(k.core.list_namespaced_persistent_volume_claim, ns),
            "HorizontalPodAutoscaler": lambda ns: k.call(
                k.autoscaling.list_namespaced_horizontal_pod_autoscaler, ns),
            "Job": lambda ns: k.call(k.batch.list_namespaced_job, ns),
            "CronJob": lambda ns: k.call(k.batch.list_namespaced_cron_job, ns),
            "NetworkPolicy": lambda ns: k.call(k.networking.list_namespaced_network_policy, ns),
            "ScalingPolicy": lambda ns: k.call(
                k.custom.list_namespaced_custom_object, *SCALING_POLICY[:2], ns, SCALING_POLICY[2]),
            "Role": lambda ns: k.call(k.rbac.list_namespaced_role, ns),
            "RoleBinding": lambda ns: k.call(k.rbac.list_namespaced_role_binding, ns),
            "ResourceQuota": lambda ns: k.call(k.core.list_namespaced_resource_quota, ns),
            "LimitRange": lambda ns: k.call(k.core.list_namespaced_limit_range, ns),
            "Node": lambda ns: k.call(k.core.list_node),
            "ClusterRole": lambda ns: k.call(k.rbac.list_cluster_role),
            "ClusterRoleBinding": lambda ns: k.call(k.rbac.list_cluster_role_binding),
        }

    def run(self, args: ListArgs) -> str:
        spread = args.kind not in CLUSTER_SCOPED and args.namespace is None
        if args.kind in CLUSTER_SCOPED:
            where = f"{args.kind} (cluster)"
        elif spread:
            where = f"{args.kind} in {', '.join(args._all_namespaces)}"
        else:
            where = f"{args.kind} in {args.namespace}"
        items = []
        for ns in args._all_namespaces if spread else (args.namespace,):
            try:
                raw = self._listers[args.kind](ns)
            except ToolError as e:  # a 404 on a list means the kind's API is not installed
                raise not_found_hint(e, where) from e
            data = raw if isinstance(raw, dict) else self.k8s.to_dict(raw)
            items += data.get("items") or []
        items.sort(key=lambda o: ((o.get("metadata") or {}).get("namespace") or "",
                                  (o.get("metadata") or {}).get("name", "")))
        if not items:
            return f"{where}: none"
        lines = [f"{where}: {len(items)}"]
        for obj in items[:MAX_ITEMS]:
            meta = obj.get("metadata") or {}
            name = f"{meta.get('namespace')}/{meta.get('name')}" if spread else meta.get("name")
            lines.append(f"- {name}: {summary(args.kind, obj)}; age {_age(meta.get('creationTimestamp'))}")
        if len(items) > MAX_ITEMS:
            lines.append(f"... {len(items) - MAX_ITEMS} more not shown")
        return "\n".join(lines)


# Status conditions whose True means trouble, and those whose False does. Any
# other condition type is not judged. v1.1: a summary that looks complete must
# not hide the signal (v1's HPA line said "desired 1" while the HPA was capped:
# Kubernetes clamps desiredReplicas to maxReplicas, and ScalingLimited said so).
BAD_WHEN_TRUE = {"ScalingLimited", "MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable",
                 "ReplicaFailure", "Failed", "FailureTarget"}
GOOD_WHEN_TRUE = {"Ready", "Available", "Progressing", "AbleToScale", "ScalingActive", "PodScheduled",
                  "Initialized", "ContainersReady", "PodReadyToStartContainers", "Complete"}


def problems(obj: dict[str, Any]) -> list[str]:
    """Abnormal status conditions, as Type=Status(Reason)."""
    out = []
    for c in (obj.get("status") or {}).get("conditions") or []:
        t, st = c.get("type"), c.get("status")
        bad = (t in BAD_WHEN_TRUE and st == "True") or (t in GOOD_WHEN_TRUE and st != "True")
        if bad:
            out.append(f"{t}={st}({c.get('reason') or '?'})")
    return out


def summary(kind: str, obj: dict[str, Any]) -> str:
    """One line of what matters for each kind, plus any abnormal condition; the full
    object is describe_resource's job."""
    line = _summary(kind, obj)
    flags = problems(obj)
    return f"{line}; PROBLEM {', '.join(flags)}" if flags else line


def _summary(kind: str, obj: dict[str, Any]) -> str:
    spec, status = obj.get("spec") or {}, obj.get("status") or {}
    if kind == "Pod":
        cs = status.get("containerStatuses") or []
        ready = sum(1 for c in cs if c.get("ready"))
        restarts = sum(c.get("restartCount") or 0 for c in cs)
        waiting = [c["state"]["waiting"].get("reason") for c in cs if (c.get("state") or {}).get("waiting")]
        extra = f", waiting {','.join(w for w in waiting if w)}" if waiting else ""
        last = [((c.get("lastState") or {}).get("terminated") or {}).get("reason") for c in cs]
        if any(last):
            extra += f", last exit {','.join(r for r in last if r)}"
        return f"{status.get('phase')}, ready {ready}/{len(spec.get('containers') or cs)}, restarts {restarts}{extra}"
    if kind in ("Deployment", "StatefulSet", "ReplicaSet"):
        return f"ready {status.get('readyReplicas') or 0}/{spec.get('replicas', 0)}"
    if kind == "DaemonSet":
        return f"ready {status.get('numberReady') or 0}/{status.get('desiredNumberScheduled') or 0}"
    if kind == "Service":
        ports = ", ".join(f"{p.get('port')}->{p.get('targetPort')}/{p.get('protocol', 'TCP')}"
                          for p in spec.get("ports") or [])
        return f"{spec.get('type', 'ClusterIP')}, ports {ports or 'none'}, selector {_labels(spec.get('selector'))}"
    if kind == "ConfigMap":
        return f"keys {', '.join(sorted(obj.get('data') or {})) or 'none'}"
    if kind == "PersistentVolumeClaim":
        return f"{status.get('phase')}, storageClass {spec.get('storageClassName')}"
    if kind == "HorizontalPodAutoscaler":
        ref = spec.get("scaleTargetRef") or {}
        return (f"target {ref.get('kind')}/{ref.get('name')}, min {spec.get('minReplicas', 1)} "
                f"max {spec.get('maxReplicas')}, current {status.get('currentReplicas')} "
                f"desired {status.get('desiredReplicas')}{_hpa_metrics(spec, status)}")
    if kind == "Job":
        return f"active {status.get('active') or 0}, succeeded {status.get('succeeded') or 0}, failed {status.get('failed') or 0}"
    if kind == "CronJob":
        return f"schedule {spec.get('schedule')}, suspended {bool(spec.get('suspend'))}"
    if kind == "NetworkPolicy":
        sel = (spec.get("podSelector") or {}).get("matchLabels")
        return f"pods {_labels(sel) if sel else 'all in namespace'}, types {','.join(spec.get('policyTypes') or [])}"
    if kind == "ScalingPolicy":
        keys = ("targetRef", "minReplicas", "maxReplicas")
        return ", ".join(f"{k} {spec[k]}" for k in keys if k in spec) or "spec " + str(spec)[:150]
    if kind in ("Role", "ClusterRole"):
        return f"{len(obj.get('rules') or [])} rule(s)"
    if kind in ("RoleBinding", "ClusterRoleBinding"):
        ref = obj.get("roleRef") or {}
        subjects = ", ".join(f"{s.get('kind')} {s.get('namespace') + '/' if s.get('namespace') else ''}{s.get('name')}"
                             for s in obj.get("subjects") or [])
        return f"{ref.get('kind')} {ref.get('name')} -> {subjects or 'no subjects'}"
    if kind == "ResourceQuota":
        hard, used = status.get("hard") or spec.get("hard") or {}, status.get("used") or {}
        return ", ".join(f"{k} {used.get(k, '?')}/{v}" for k, v in sorted(hard.items())) or "no limits"
    if kind == "LimitRange":
        return "; ".join(_limit_item(i) for i in spec.get("limits") or []) or "no limits"
    if kind == "Node":
        ready = next((c.get("status") for c in status.get("conditions") or [] if c.get("type") == "Ready"), "?")
        taints = ",".join(f"{t.get('key')}:{t.get('effect')}" for t in spec.get("taints") or []) or "none"
        return f"Ready={ready}, unschedulable {bool(spec.get('unschedulable'))}, taints {taints}"
    return "-"


def _hpa_metrics(spec: dict[str, Any], status: dict[str, Any]) -> str:
    """', cpu 398%/70%': current against target utilization, per resource metric."""
    targets = {m["resource"]["name"]: (m["resource"].get("target") or {}).get("averageUtilization")
               for m in spec.get("metrics") or [] if m.get("type") == "Resource" and m.get("resource")}
    out = []
    for m in status.get("currentMetrics") or []:
        r = m.get("resource") if m.get("type") == "Resource" else None
        if r and (r.get("current") or {}).get("averageUtilization") is not None:
            out.append(f"{r['name']} {r['current']['averageUtilization']}%/{targets.get(r['name'])}%")
    return ", " + ", ".join(out) if out else ""


def _limit_item(item: dict[str, Any]) -> str:
    """'Container: default cpu=100m memory=64Mi, max memory=128Mi': each bound a pod is held to."""
    parts = []
    for key in ("default", "defaultRequest", "min", "max", "maxLimitRequestRatio"):
        if item.get(key):
            parts.append(f"{key} " + " ".join(f"{r}={v}" for r, v in sorted(item[key].items())))
    return f"{item.get('type', '?')}: {', '.join(parts) or 'no bounds'}"


def _labels(sel: dict[str, str] | None) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted((sel or {}).items())) or "none"


def _age(ts: str | None) -> str:
    if not ts:
        return "?"
    seconds = int((datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= 2 * size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"
