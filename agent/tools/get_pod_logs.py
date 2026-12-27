"""get_pod_logs: the last lines a container wrote.

Log text is attacker-controlled (anyone using the app can get text into it),
so it reaches the model only inside the untrusted_data field (README §7).
"""

from __future__ import annotations

from pydantic import Field

from agent.errors import ToolError
from agent.tools.base import Tool, ToolArgs
from agent.tools.fields import (
    ContainerName,
    Duration,
    K8sName,
    Namespace,
    duration_seconds,
)
from agent.tools.k8s import K8s, not_found_hint

# Hard cap on what the API server sends back, before our own truncation:
# 500 very long lines must not pull megabytes into the worker.
LIMIT_BYTES = 256 * 1024


class LogsArgs(ToolArgs):
    namespace: Namespace
    pod: K8sName
    container: ContainerName | None = Field(
        default=None, description="required when the pod has more than one container"
    )
    previous: bool = Field(
        default=False,
        description="logs of the previous, crashed instance of the container "
        "(use after a restart or OOMKill)",
    )
    max_lines: int = Field(default=200, ge=1, le=500)
    since: Duration | None = None


class GetPodLogs(Tool):
    name = "get_pod_logs"
    description = (
        "Read the last lines of a container's log, with timestamps. Set previous=true "
        "to read the instance that crashed before the current restart. If the pod has "
        "several containers, the error lists them: call again with container set."
    )
    Args = LogsArgs
    max_output_tokens = 3000
    keep = "tail"  # the crash is at the bottom

    def __init__(self, k8s: K8s):
        self.k8s = k8s

    def run(self, args: LogsArgs) -> str:
        kwargs = {
            "tail_lines": args.max_lines,
            "timestamps": True,
            "previous": args.previous,
            "limit_bytes": LIMIT_BYTES,
        }
        if args.container:
            kwargs["container"] = args.container
        if args.since:
            kwargs["since_seconds"] = duration_seconds(args.since)
        try:
            # _preload_content=False: take the raw bytes. Otherwise the client
            # tries to JSON-decode the log, and a single JSON-looking line
            # comes back as a Python dict repr instead of the text.
            resp = self.k8s.call(
                self.k8s.core.read_namespaced_pod_log,
                args.pod,
                args.namespace,
                _preload_content=False,
                **kwargs,
            )
        except ToolError as e:
            raise not_found_hint(e, f"pod {args.namespace}/{args.pod}") from e
        text = resp.data.decode("utf-8", errors="replace").rstrip("\n")
        which = f"{args.namespace}/{args.pod}{'/' + args.container if args.container else ''}"
        label = f"logs of {which}{' (previous instance)' if args.previous else ''}"
        if not text:
            return f"{label}: no log lines"
        return f"{label}, last {len(text.splitlines())} line(s):\n{text}"
