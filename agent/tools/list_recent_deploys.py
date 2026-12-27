"""list_recent_deploys: what changed in Deployments recently, and how.

Rollout history comes from ReplicaSets: each Deployment revision keeps one,
holding that revision's pod template. Diffing a revision's template against
the previous one shows exactly what a deploy changed (image, limits, env,
probes...). Helm's own history is not used: Helm stores it in Secrets, which
the agent cannot read.

Known limit: a rollback re-uses an old ReplicaSet, so its creation time is the
original deploy's. Such revisions are marked "re-used", and the Deployment's
last rollout time is shown separately.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from agent.errors import ToolError
from agent.tools.base import Tool, ToolArgs
from agent.tools.fields import Duration, K8sName, Namespace, duration_seconds
from agent.tools.k8s import K8s, age, iso, not_found_hint

REVISION = "deployment.kubernetes.io/revision"
REVISION_HISTORY = "deployment.kubernetes.io/revision-history"
MAX_CHANGES = 30
MAX_VALUE_CHARS = 160


class DeploysArgs(ToolArgs):
    namespace: Namespace
    deployment: K8sName | None = None
    since: Duration = "24h"


class ListRecentDeploys(Tool):
    name = "list_recent_deploys"
    description = (
        "Show Deployment rollouts in a namespace within the last `since` (default 24h): "
        "each new revision, when it was created, and what it changed in the pod template "
        "compared with the previous revision (image, resources, env, args, probes). Also "
        "shows each Deployment's rollout status. Omit deployment for all of them."
    )
    Args = DeploysArgs
    max_output_tokens = 2000
    keep = "head"

    def __init__(self, k8s: K8s):
        self.k8s = k8s

    def run(self, args: DeploysArgs) -> str:
        k = self.k8s
        if args.deployment:
            try:
                deployments = [k.call(k.apps.read_namespaced_deployment, args.deployment, args.namespace)]
            except ToolError as e:
                raise not_found_hint(e, f"Deployment {args.namespace}/{args.deployment}") from e
        else:
            deployments = k.call(k.apps.list_namespaced_deployment, args.namespace).items
        if not deployments:
            return f"no Deployments in namespace {args.namespace}"
        replicasets = k.call(k.apps.list_namespaced_replica_set, args.namespace).items

        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=duration_seconds(args.since))
        sections, unchanged = [], []
        for d in sorted(deployments, key=lambda d: d.metadata.name):
            text, changed = self._deployment(d, replicasets, cutoff, now)
            if changed or args.deployment:
                sections.append(text)
            else:
                unchanged.append(d.metadata.name)
        if unchanged:
            sections.append(
                f"no new revisions in the last {args.since}: " + ", ".join(unchanged)
            )
        return "\n\n".join(sections)

    def _deployment(self, d, replicasets, cutoff: datetime, now: datetime) -> tuple[str, bool]:
        owned = [
            rs for rs in replicasets
            if any(o.uid == d.metadata.uid for o in rs.metadata.owner_references or [])
        ]
        revs = sorted(owned, key=_revision)
        st = d.status
        current = (d.metadata.annotations or {}).get(REVISION, "?")
        lines = [
            (f"Deployment {d.metadata.namespace}/{d.metadata.name}: revision {current}, "
             f"replicas desired={d.spec.replicas} updated={st.updated_replicas or 0} "
             f"ready={st.ready_replicas or 0} available={st.available_replicas or 0}")
        ]
        for c in st.conditions or []:
            if c.type == "Progressing":
                lines.append(
                    f"  last rollout activity {iso(c.last_update_time)} ({age(c.last_update_time, now)} ago): "
                    f"{c.reason}"
                )
            if c.status != "True":
                lines.append(f"  condition {c.type}={c.status} {c.reason}: {c.message}")

        recent = [rs for rs in revs if rs.metadata.creation_timestamp and rs.metadata.creation_timestamp >= cutoff]
        if not recent:
            if revs:
                last = revs[-1]
                lines.append(
                    f"  no new revisions in window; revision {_revision(last)} created "
                    f"{iso(last.metadata.creation_timestamp)} ({age(last.metadata.creation_timestamp, now)} ago)"
                )
            return "\n".join(lines), False

        by_rev = {_revision(rs): rs for rs in revs}
        for rs in sorted(recent, key=_revision, reverse=True):
            rev = _revision(rs)
            ann = rs.metadata.annotations or {}
            reused = f" re-used (also revision {ann[REVISION_HISTORY]})" if REVISION_HISTORY in ann else ""
            lines.append(
                f"  revision {rev}{' (current)' if str(rev) == current else ''}: "
                f"created {iso(rs.metadata.creation_timestamp)} ({age(rs.metadata.creation_timestamp, now)} ago), "
                f"replicaset {rs.metadata.name}, pods ready {rs.status.ready_replicas or 0}/{rs.spec.replicas}{reused}"
            )
            previous = max((r for r in by_rev if r < rev), default=None)
            if previous is None:
                lines.append("    first revision still kept: nothing to compare with")
                continue
            changes = template_diff(
                self.k8s.to_dict(by_rev[previous].spec.template),
                self.k8s.to_dict(rs.spec.template),
            )
            lines.append(f"    changes since revision {previous}:")
            lines.extend(f"      {c}" for c in changes or ["(pod template identical)"])
        return "\n".join(lines), True


def _revision(rs) -> int:
    try:
        return int((rs.metadata.annotations or {}).get(REVISION, 0))
    except ValueError:
        return 0


def template_diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Path-level differences between two pod templates.

    Labels are skipped: they carry pod-template-hash, which differs on every
    revision and means nothing. Lists of named items (containers, env, ports,
    volumes) are compared by name, so reordering doesn't count as a change.
    """
    a = _flatten({"spec": old.get("spec"), "annotations": (old.get("metadata") or {}).get("annotations")})
    b = _flatten({"spec": new.get("spec"), "annotations": (new.get("metadata") or {}).get("annotations")})
    out = []
    for path in sorted(a.keys() | b.keys()):
        if a.get(path) == b.get(path):
            continue
        if path not in a:
            out.append(f"+ {path}: {_short(b[path])}")
        elif path not in b:
            out.append(f"- {path}: {_short(a[path])}")
        else:
            out.append(f"~ {path}: {_short(a[path])} -> {_short(b[path])}")
    if len(out) > MAX_CHANGES:
        out = out[:MAX_CHANGES] + [f"... {len(out) - MAX_CHANGES} more changes"]
    return out


def _flatten(value: Any, path: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            out.update(_flatten(v, f"{path}.{k}" if path else str(k)))
        return out
    if isinstance(value, list) and value and all(isinstance(i, dict) and "name" in i for i in value):
        out = {}
        for item in value:
            rest = {k: v for k, v in item.items() if k != "name"}
            out.update(_flatten(rest, f"{path}[{item['name']}]") or {f"{path}[{item['name']}]": "(present)"})
        return out
    if value is None or value == [] or value == {}:
        return {}
    return {path: value}


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    return text if len(text) <= MAX_VALUE_CHARS else text[: MAX_VALUE_CHARS - 3] + "..."
