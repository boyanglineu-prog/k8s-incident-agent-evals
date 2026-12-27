"""list_events: recent Kubernetes events in a namespace (like `kubectl get events`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import Field

from agent.tools.base import Tool, ToolArgs
from agent.tools.fields import Duration, K8sName, Namespace, duration_seconds
from agent.tools.k8s import K8s, iso

KIND_PATTERN = r"^[A-Z][A-Za-z]{0,62}$"


class EventsArgs(ToolArgs):
    namespace: Namespace
    # Narrow to one object. Both optional: omit for the whole namespace.
    kind: str | None = Field(default=None, pattern=KIND_PATTERN, description="e.g. Pod, Deployment")
    name: K8sName | None = None
    since: Duration = "1h"
    warnings_only: bool = False
    limit: int = Field(default=50, ge=1, le=200)


class ListEvents(Tool):
    name = "list_events"
    description = (
        "List Kubernetes events in a namespace, oldest first, newest last: scheduling "
        "failures, image pull errors, OOM kills, probe failures, back-offs, scaling. "
        "Optionally narrow to one object by kind and name. Kubernetes keeps events "
        "for about 1 hour, so older history is usually gone."
    )
    Args = EventsArgs
    max_output_tokens = 2000
    keep = "tail"  # newest events are at the end

    def __init__(self, k8s: K8s):
        self.k8s = k8s

    def run(self, args: EventsArgs) -> str:
        selectors = []
        if args.kind:
            selectors.append(f"involvedObject.kind={args.kind}")
        if args.name:
            selectors.append(f"involvedObject.name={args.name}")
        if args.warnings_only:
            selectors.append("type=Warning")
        result = self.k8s.call(
            self.k8s.core.list_namespaced_event,
            args.namespace,
            field_selector=",".join(selectors) or None,
        )
        cutoff = datetime.now(UTC) - timedelta(seconds=duration_seconds(args.since))
        rows = []
        for ev in result.items:
            when = _event_time(ev)
            if when is not None and when < cutoff:
                continue
            rows.append((when or cutoff, ev))
        rows.sort(key=lambda r: r[0])
        total = len(rows)
        rows = rows[-args.limit :]

        scope = f"{args.kind or ''}{'/' if args.kind and args.name else ''}{args.name or ''}"
        header = f"events in {args.namespace}{' for ' + scope if scope else ''}, last {args.since}"
        if not rows:
            return f"{header}: none"
        lines = [f"{header}: {total} event(s){f', showing newest {len(rows)}' if total > len(rows) else ''}"]
        for when, ev in rows:
            obj = ev.involved_object
            count = _event_count(ev)
            lines.append(
                f"{iso(when)} {ev.type or '-'} {ev.reason or '-'} "
                f"{obj.kind}/{obj.name}{f' (x{count})' if count > 1 else ''}: "
                f"{(ev.message or '').strip()}"
            )
        return "\n".join(lines)


def _event_time(ev) -> datetime | None:
    # Old-style events fill last_timestamp; new-style ones fill event_time and
    # series. Use whichever is newest.
    candidates = [
        ev.last_timestamp,
        ev.series.last_observed_time if ev.series else None,
        ev.event_time,
        ev.first_timestamp,
        ev.metadata.creation_timestamp if ev.metadata else None,
    ]
    return next((t for t in candidates if t is not None), None)


def _event_count(ev) -> int:
    if ev.series and ev.series.count:
        return ev.series.count
    return ev.count or 1
