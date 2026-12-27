"""Constrained argument types shared by the tools (README §4, "Schema design").

The goal is that a malformed call fails validation before it reaches the
cluster: names must look like Kubernetes names, namespaces must be on the
allowlist, durations must parse and stay within 24h.
"""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints, ValidationInfo

# RFC 1123 subdomain: what Kubernetes accepts for most object names
# (pods, deployments, configmaps...). Lowercase, digits, '-' and '.'.
K8S_NAME_PATTERN = r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$"
# RFC 1123 label: what Kubernetes accepts for namespace and container names.
K8S_LABEL_PATTERN = r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"

K8sName = Annotated[str, StringConstraints(pattern=K8S_NAME_PATTERN, min_length=1, max_length=253)]
ContainerName = Annotated[str, StringConstraints(pattern=K8S_LABEL_PATTERN, min_length=1, max_length=63)]

# The validation context carries the namespaces the agent may look at, set
# once in ToolRegistry from configuration. The registry also copies them into
# each tool's JSON schema as an enum, so the model sees the closed list.
NAMESPACES_CONTEXT_KEY = "namespaces"


def _allowed_namespace(value: str, info: ValidationInfo) -> str:
    allowed = (info.context or {}).get(NAMESPACES_CONTEXT_KEY)
    if allowed is not None and value not in allowed:
        raise ValueError(f"namespace must be one of {sorted(allowed)}")
    return value


Namespace = Annotated[
    str,
    StringConstraints(pattern=K8S_LABEL_PATTERN, min_length=1, max_length=63),
    AfterValidator(_allowed_namespace),
]

MAX_LOOKBACK_SECONDS = 24 * 3600
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
DURATION_PATTERN = r"^[1-9][0-9]{0,4}[smh]$"


def duration_seconds(value: str) -> int:
    m = re.fullmatch(r"([0-9]+)([smh])", value)
    if not m:
        raise ValueError(f"not a duration: {value!r}")
    return int(m.group(1)) * _UNIT_SECONDS[m.group(2)]


def _within_24h(value: str) -> str:
    if duration_seconds(value) > MAX_LOOKBACK_SECONDS:
        raise ValueError("duration must be at most 24h")
    return value


# "30s", "15m", "6h"; at most 24h. One form for every tool, so the model
# doesn't have to learn several.
Duration = Annotated[
    str,
    StringConstraints(pattern=DURATION_PATTERN),
    AfterValidator(_within_24h),
]
