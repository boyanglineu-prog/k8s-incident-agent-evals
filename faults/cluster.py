"""Cluster access for the fault harness: kubectl, and Prometheus via the API server.

The harness is the person breaking things, not the agent: it uses the admin
kubeconfig, and refuses any context but the local kind cluster.
"""

from __future__ import annotations

import json
import subprocess
import urllib.parse
from datetime import UTC, datetime
from typing import Any

CONTEXT = "kind-agent-dev"
PROM_PROXY = "/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-prometheus:http-web/proxy"


class ClusterError(RuntimeError):
    pass


class Kubectl:
    def __init__(self, context: str = CONTEXT):
        if context != CONTEXT:
            raise ClusterError(f"the fault harness only runs against {CONTEXT}, not {context}")
        self.context = context

    def run(self, *args: str, input: str | None = None, check: bool = True, timeout: float = 120) -> str:
        cmd = ["kubectl", "--context", self.context, *args]
        out = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout, check=False)
        if check and out.returncode != 0:
            raise ClusterError(f"{' '.join(cmd)}: {out.stderr.strip() or out.stdout.strip()}")
        return out.stdout

    def get_json(self, resource: str, name: str | None = None, namespace: str | None = None,
                 selector: str | None = None) -> dict[str, Any]:
        args = ["get", resource]
        if name:
            args.append(name)
        if namespace:
            args += ["-n", namespace]
        if selector:
            args += ["-l", selector]
        return json.loads(self.run(*args, "-o", "json"))

    def apply_json(self, obj: dict[str, Any], verb: str = "apply") -> None:
        self.run(verb, "-f", "-", input=json.dumps(obj))

    # ---- Prometheus, through the API server's service proxy ----

    def prom(self, path: str, params: dict[str, str] | None = None) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        body = json.loads(self.run("get", "--raw", f"{PROM_PROXY}{path}{query}"))
        if body.get("status") != "success":
            raise ClusterError(f"prometheus {path}: {body.get('error')}")
        return body["data"]

    def query(self, promql: str) -> list[dict[str, Any]]:
        return self.prom("/api/v1/query", {"query": promql})["result"]

    def alerts(self) -> list[dict[str, Any]]:
        """Pending and firing alerts, with labels, annotations and activeAt."""
        return self.prom("/api/v1/alerts")["alerts"]


def parse_time(value: str) -> datetime:
    # Prometheus gives nanosecond precision ("...12.123456789Z"); Python takes micro.
    head, _, frac = value.rstrip("Z").partition(".")
    micro = (frac + "000000")[:6] if frac else "000000"
    return datetime.fromisoformat(f"{head}.{micro}+00:00").astimezone(UTC)


def strip_for_restore(obj: dict[str, Any]) -> dict[str, Any]:
    """An object as fetched, minus server-owned fields, ready for `kubectl replace`."""
    obj = json.loads(json.dumps(obj))
    meta = obj.get("metadata", {})
    for key in ("resourceVersion", "uid", "creationTimestamp", "generation", "managedFields", "selfLink"):
        meta.pop(key, None)
    obj.pop("status", None)
    return obj
