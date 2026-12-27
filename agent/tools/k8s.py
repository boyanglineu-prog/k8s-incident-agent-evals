"""Kubernetes API access shared by the Kubernetes tools.

Two jobs:
- build the API clients (in-cluster or kubeconfig, optional impersonation,
  no hidden retries);
- turn every failure of an API call into a typed ToolError.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

import urllib3
import yaml
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from agent.config import AgentSettings
from agent.errors import ToolError, from_http_status, from_network, permanent

T = TypeVar("T")


@dataclass(frozen=True)
class K8s:
    """The API groups the tools use, plus the per-request timeout."""

    api: client.ApiClient
    core: client.CoreV1Api
    apps: client.AppsV1Api
    batch: client.BatchV1Api
    autoscaling: client.AutoscalingV2Api
    networking: client.NetworkingV1Api
    discovery: client.DiscoveryV1Api
    custom: client.CustomObjectsApi
    rbac: client.RbacAuthorizationV1Api
    timeout: float

    @classmethod
    def from_settings(cls, s: AgentSettings) -> K8s:
        cfg = client.Configuration()
        if s.kube_context:
            config.load_kube_config(context=s.kube_context, client_configuration=cfg)
        else:
            config.load_incluster_config(client_configuration=cfg)
        # urllib3 would otherwise retry failed connections on its own. Retries
        # are the agent's decision (Stage 4), and the baseline must not get
        # them for free.
        cfg.retries = 0
        api = client.ApiClient(cfg)
        if s.kube_impersonate:
            api.set_default_header("Impersonate-User", s.kube_impersonate)
        return cls.from_api_client(api, timeout=s.request_timeout_s)

    @classmethod
    def from_api_client(cls, api: client.ApiClient, *, timeout: float = 10.0) -> K8s:
        return cls(
            api=api,
            core=client.CoreV1Api(api),
            apps=client.AppsV1Api(api),
            batch=client.BatchV1Api(api),
            autoscaling=client.AutoscalingV2Api(api),
            networking=client.NetworkingV1Api(api),
            discovery=client.DiscoveryV1Api(api),
            custom=client.CustomObjectsApi(api),
            rbac=client.RbacAuthorizationV1Api(api),
            timeout=timeout,
        )

    def call(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run one API call with the timeout, translating every failure."""
        try:
            return fn(*args, _request_timeout=self.timeout, **kwargs)
        except ApiException as e:
            if e.status == 0:  # the client's way of saying "no HTTP response"
                raise from_network(e) from e
            raise from_http_status(
                e.status, _api_message(e), retry_after=_retry_after(e)
            ) from e
        except (urllib3.exceptions.HTTPError, OSError) as e:
            raise from_network(e) from e

    def to_dict(self, obj: Any) -> Any:
        """A client model object as plain JSON-style data (camelCase keys)."""
        return self.api.sanitize_for_serialization(obj)


def not_found_hint(e: ToolError, what: str) -> ToolError:
    """Make a 404 say what was missing, in words the model can act on."""
    if e.message.startswith("HTTP 404"):
        return permanent(f"{what} not found")
    return e


def _api_message(e: ApiException) -> str:
    # The body is a Status object; its "message" is the useful part
    # ('pods "x" not found', 'container name must be specified ...').
    try:
        return json.loads(e.body)["message"]
    except (TypeError, ValueError, KeyError):
        return e.reason or "error"


def _retry_after(e: ApiException) -> float | None:
    value = (e.headers or {}).get("Retry-After")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


# ---- formatting helpers shared by the tools ----

# Fields that are long, change on every write, and say nothing about health.
_NOISE_ANNOTATIONS = {
    "kubectl.kubernetes.io/last-applied-configuration",
    "deployment.kubernetes.io/desired-replicas",
    "deployment.kubernetes.io/max-replicas",
}


def clean_object(obj: dict[str, Any]) -> dict[str, Any]:
    """Drop bookkeeping fields and order the object metadata, status, spec.

    Status goes before spec because output is cut from the end when too long,
    and status (restarts, OOMKilled, conditions) is what an investigation
    needs first.
    """
    meta = dict(obj.get("metadata") or {})
    for key in ("managedFields", "resourceVersion", "uid", "generateName", "selfLink"):
        meta.pop(key, None)
    if meta.get("annotations"):
        meta["annotations"] = {
            k: v for k, v in meta["annotations"].items() if k not in _NOISE_ANNOTATIONS
        } or None
    meta = {k: v for k, v in meta.items() if v}
    out: dict[str, Any] = {"kind": obj.get("kind"), "metadata": meta}
    for key in ("status", "spec", "data", "binaryData"):
        if key in obj and obj[key] is not None:
            out[key] = obj[key]
    for key, value in obj.items():
        if key not in out and key not in ("apiVersion", "metadata") and value is not None:
            out[key] = value
    return out


def to_yaml(data: Any) -> str:
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, width=120)


def iso(ts: datetime | str | None) -> str:
    if ts is None:
        return "-"
    if isinstance(ts, str):
        return ts
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def age(ts: datetime | None, now: datetime | None = None) -> str:
    if ts is None:
        return "?"
    seconds = int(((now or datetime.now(UTC)) - ts).total_seconds())
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"
