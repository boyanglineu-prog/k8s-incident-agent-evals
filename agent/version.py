"""Which agent produced a run: a version label bumped by hand, plus a fingerprint
computed from everything that shapes the model's behaviour.

Improvements are measured as new versions against v0, the frozen Stage 3
baseline (CLAUDE.md), so every recorded run must say which agent made it.

The fingerprint hashes what the model is shown or what decides its first
evidence: the system prompt, the nudge, every tool's name, description, schema
and output budget, the report tool, the spine's code and (from v1.1) the
tools' code. KNOWN pins the
fingerprint of each released version; a test fails when the behaviour changes
without a version bump, so two different agents can never share a label.
Records written before this file existed carry no version: they are v0.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

AGENT_VERSION = "v2.1"
BASELINE_VERSION = "v0"

# version → fingerprint. Add a line when bumping AGENT_VERSION; never edit an old one.
# From v1.1 the fingerprint also covers the tools' code; v0 and v1 were pinned before that.
KNOWN: dict[str, str] = {
    "v0": "e7a5e3d156a2",  # the Stage 3 baseline (commit a1bc509)
    "v1": "d9810053defd",  # tools only: list_resources; Role, RoleBinding, ResourceQuota in describe_resource
    "v1.1": "03a6a07f3b08",  # list_resources summaries flag abnormal conditions; HPA utilization; pod last exit; taint names
    "v2": "b6e2c27513c2",  # spine context (recent deploys, autoscalers, network policies); prompt: cause not symptom, benign = intended state
    "v2.1": "cd3111caa089",  # tools: LimitRange, ClusterRole, ClusterRoleBinding; list_resources without namespace spans the allowlist
}

_HERE = Path(__file__).parent


def fingerprint() -> str:
    from agent.loop import NUDGE, SYSTEM_PROMPT  # late: loop imports this module
    from agent.report import report_tool_spec
    from agent.tools import TOOL_CLASSES

    tools = [{"name": t.name, "description": t.description, "schema": t.Args.model_json_schema(),
              "max_output_tokens": t.max_output_tokens, "keep": t.keep} for t in TOOL_CLASSES]
    parts = {
        "system_prompt": SYSTEM_PROMPT,
        "nudge": NUDGE,
        "tools": tools,
        "report_tool": report_tool_spec(),
        "spine": (_HERE / "spine.py").read_text(),
        # What the tools return is behaviour too (v1.1 changed only list_resources' output,
        # which names and schemas alone did not catch).
        "tool_code": {p.name: p.read_text() for p in sorted((_HERE / "tools").glob("*.py"))},
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]


# Spine fingerprint: just the spine's code. Stage 4 replays recorded spine runs,
# which only reproduce under the spine that made them, so records carry it and
# evals/replay.py uses the newest record per fault made by the current spine.
# Records written before it existed (v0 to v1.1, one unchanged spine) are V0_SPINE.
V0_SPINE = "009d15b25bdc"


def spine_fingerprint() -> str:
    return hashlib.sha256((_HERE / "spine.py").read_bytes()).hexdigest()[:12]


def record_spine(investigation: dict) -> str:
    return investigation.get("spine_fingerprint") or V0_SPINE


def record_version(investigation: dict) -> str:
    """The version an --agent record was made with (records before versioning are v0)."""
    return investigation.get("version") or BASELINE_VERSION
