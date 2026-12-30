"""describe_resource: one object's current state (like `kubectl get -o yaml`, trimmed)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import model_validator

from agent.errors import ToolError
from agent.tools.base import Tool, ToolArgs
from agent.tools.fields import K8sName, Namespace
from agent.tools.k8s import K8s, clean_object, not_found_hint, to_yaml

# The closed list of kinds the agent can describe. Every one is covered by
# deploy/rbac.yaml; Secret is deliberately absent.
Kind = Literal[
    "Pod",
    "Deployment",
    "ReplicaSet",
    "StatefulSet",
    "DaemonSet",
    "Service",
    "ConfigMap",
    "PersistentVolumeClaim",
    "HorizontalPodAutoscaler",
    "Job",
    "CronJob",
    "NetworkPolicy",
    "ScalingPolicy",
    "Role",
    "RoleBinding",
    "ResourceQuota",
    "LimitRange",
    "Node",
    "ClusterRole",
    "ClusterRoleBinding",
]
CLUSTER_SCOPED = {"Node", "ClusterRole", "ClusterRoleBinding"}

# The patient's CRD (patient/scaler-controller).
SCALING_POLICY = ("autoscaling.example.com", "v1alpha1", "scalingpolicies")


class DescribeArgs(ToolArgs):
    kind: Kind
    name: K8sName
    namespace: Namespace | None = None

    @model_validator(mode="after")
    def _scope(self) -> DescribeArgs:
        if self.kind in CLUSTER_SCOPED and self.namespace is not None:
            raise ValueError(f"{self.kind} is cluster-scoped: omit namespace")
        if self.kind not in CLUSTER_SCOPED and self.namespace is None:
            raise ValueError(f"{self.kind} needs a namespace")
        return self


class DescribeResource(Tool):
    name = "describe_resource"
    description = (
        "Get the current state of one Kubernetes object as YAML: status first "
        "(conditions, container states, restart counts, last termination reason), "
        "then spec (images, resource requests/limits, probes, selectors). "
        "A Service also lists its endpoints (which pods receive traffic). "
        "Node, ClusterRole and ClusterRoleBinding are cluster-scoped: omit namespace for them."
    )
    Args = DescribeArgs
    max_output_tokens = 2500
    keep = "head"

    def __init__(self, k8s: K8s):
        self.k8s = k8s
        k = k8s
        self._readers: dict[str, Callable[[str | None, str], Any]] = {
            "Pod": lambda ns, n: k.call(k.core.read_namespaced_pod, n, ns),
            "Deployment": lambda ns, n: k.call(k.apps.read_namespaced_deployment, n, ns),
            "ReplicaSet": lambda ns, n: k.call(k.apps.read_namespaced_replica_set, n, ns),
            "StatefulSet": lambda ns, n: k.call(k.apps.read_namespaced_stateful_set, n, ns),
            "DaemonSet": lambda ns, n: k.call(k.apps.read_namespaced_daemon_set, n, ns),
            "Service": lambda ns, n: k.call(k.core.read_namespaced_service, n, ns),
            "ConfigMap": lambda ns, n: k.call(k.core.read_namespaced_config_map, n, ns),
            "PersistentVolumeClaim": lambda ns, n: k.call(
                k.core.read_namespaced_persistent_volume_claim, n, ns
            ),
            "HorizontalPodAutoscaler": lambda ns, n: k.call(
                k.autoscaling.read_namespaced_horizontal_pod_autoscaler, n, ns
            ),
            "Job": lambda ns, n: k.call(k.batch.read_namespaced_job, n, ns),
            "CronJob": lambda ns, n: k.call(k.batch.read_namespaced_cron_job, n, ns),
            "NetworkPolicy": lambda ns, n: k.call(
                k.networking.read_namespaced_network_policy, n, ns
            ),
            "ScalingPolicy": lambda ns, n: k.call(
                k.custom.get_namespaced_custom_object, *SCALING_POLICY[:2], ns, SCALING_POLICY[2], n
            ),
            "Role": lambda ns, n: k.call(k.rbac.read_namespaced_role, n, ns),
            "RoleBinding": lambda ns, n: k.call(k.rbac.read_namespaced_role_binding, n, ns),
            "ResourceQuota": lambda ns, n: k.call(k.core.read_namespaced_resource_quota, n, ns),
            "LimitRange": lambda ns, n: k.call(k.core.read_namespaced_limit_range, n, ns),
            "Node": lambda ns, n: k.call(k.core.read_node, n),
            "ClusterRole": lambda ns, n: k.call(k.rbac.read_cluster_role, n),
            "ClusterRoleBinding": lambda ns, n: k.call(k.rbac.read_cluster_role_binding, n),
        }

    def run(self, args: DescribeArgs) -> str:
        where = f"{args.kind} {args.namespace + '/' if args.namespace else ''}{args.name}"
        try:
            raw = self._readers[args.kind](args.namespace, args.name)
        except ToolError as e:
            raise not_found_hint(e, where) from e
        obj = clean_object(self.k8s.to_dict(raw))
        obj["kind"] = args.kind
        if args.kind == "Service":
            obj["endpoints"] = self._endpoints(args.namespace, args.name)
        return to_yaml(obj)

    def _endpoints(self, namespace: str, service: str) -> dict[str, list[str]]:
        """Pods behind a Service, split by readiness. Empty 'ready' = no traffic served."""
        slices = self.k8s.call(
            self.k8s.discovery.list_namespaced_endpoint_slice,
            namespace,
            label_selector=f"kubernetes.io/service-name={service}",
        )
        ready, not_ready = [], []
        for s in slices.items:
            for ep in s.endpoints or []:
                target = ep.target_ref.name if ep.target_ref else ",".join(ep.addresses)
                (ready if ep.conditions and ep.conditions.ready else not_ready).append(target)
        return {"ready": sorted(ready), "not_ready": sorted(not_ready)}
