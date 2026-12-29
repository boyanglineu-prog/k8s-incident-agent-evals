"""Replay: the agent's tools answered from faults/recorded/ instead of a cluster.

Each fault's record holds the spine's calls and results, taken while the
fault was live. Which record is replayed is pinned per spine fingerprint in
`evals/stage4_recordings.json` (`python -m evals.replay --pin` writes the
current spine's latest records), so new fault runs don't move Stage 4's
gated numbers; only code changes do. Without a pin the latest records are
used and Stage 4 reports itself unpinned. A ReplayTool keeps the real tool's name and argument
schema and returns the recorded result for an identical call (same tool,
same validated arguments); a recorded error is raised again as the same
typed error. A call that was never recorded gets a PERMANENT "not recorded"
error, which is what CI replay of model runs will see for new branches.

ReplayPicker rebuilds the pod list the spine saw, from the recorded calls
(which pod's logs it read, whether it read the previous container, which
pods its metrics queries named), so run_spine() makes exactly the recorded
calls. `fidelity()` checks that it does, for every fault.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.errors import ErrorKind, ToolError
from agent.evidence import EvidenceLog
from agent.spine import PodInfo, Target, run_spine
from agent.tools.base import Tool, ToolRegistry
from agent.tools.describe_resource import DescribeResource
from agent.tools.get_pod_logs import GetPodLogs
from agent.tools.list_events import ListEvents
from agent.tools.list_recent_deploys import ListRecentDeploys
from agent.tools.list_resources import ListResources
from agent.tools.prometheus_query import PrometheusQuery
from agent.version import record_spine, spine_fingerprint

RECORDED = Path(__file__).resolve().parent.parent / "faults" / "recorded"
# The real tools: a replayed tool keeps their schema, output budget and cut direction.
REAL = {t.name: t for t in (DescribeResource, ListEvents, GetPodLogs, PrometheusQuery, ListRecentDeploys,
                            ListResources)}
PINS = Path(__file__).resolve().parent / "stage4_recordings.json"
NAMESPACES = ["inference", "monitoring", "scaler-controller-system", "kube-system"]


@dataclass(frozen=True)
class Recording:
    fault_id: str
    alert: dict[str, Any]
    evidence: list[dict[str, Any]]  # the spine's calls, in order
    record: str = ""  # the record's file stem, e.g. 20261228T192514


def call_key(tool: str, args: dict[str, Any]) -> str:
    return tool + json.dumps(args, sort_keys=True, default=str)


def load_pins(pins: Path = PINS) -> dict[str, dict[str, str]]:
    return json.loads(pins.read_text()) if pins.exists() else {}


def load_recordings(root: Path = RECORDED, spine: str | None = None, pins: Path | None = PINS) -> list[Recording]:
    """Per fault, the record that captured an alert and the spine's evidence (a
    --spine record, or the spine part of an --agent record's first run), made by
    the current spine (agent/version.py): another spine's calls can't be replayed.
    The pinned record for this spine if there is a pin, else the latest."""
    spine = spine or spine_fingerprint()
    pinned = load_pins(pins).get(spine) if pins else None
    if pinned is not None:
        out = []
        for fault_id, stem in sorted(pinned.items()):
            rec = _recording(root / fault_id / f"{stem}.json", spine)
            if rec is None:
                raise ValueError(f"pinned record {fault_id}/{stem} is missing or has no spine {spine} evidence")
            out.append(rec)
        return out
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        for path in sorted(d.glob("*.json"), reverse=True):
            if (rec := _recording(path, spine)) is not None:
                out.append(rec)
                break
    return out


def is_pinned(spine: str | None = None, pins: Path = PINS) -> bool:
    return (spine or spine_fingerprint()) in load_pins(pins)


def _recording(path: Path, spine: str) -> Recording | None:
    if not path.exists():
        return None
    r = json.loads(path.read_text())
    inv = r.get("investigation") or {}
    evidence = spine_evidence(inv)
    if r.get("alert") and evidence is not None and record_spine(inv) == spine:
        return Recording(path.parent.name, r["alert"], evidence, path.stem)
    return None


def pin(root: Path = RECORDED, pins: Path = PINS) -> dict[str, str]:
    """Pin the current spine's latest recordings (a deliberate, reviewed change, like the baseline)."""
    spine = spine_fingerprint()
    chosen = {r.fault_id: r.record for r in load_recordings(root, spine, pins=None)}
    data = {**load_pins(pins), spine: chosen}
    pins.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return chosen


def spine_evidence(inv: dict[str, Any]) -> list[dict[str, Any]] | None:
    if inv.get("kind") == "spine" and "evidence" in inv:
        return inv["evidence"]
    if inv.get("kind") == "agent" and inv.get("runs"):
        return [e for e in inv["runs"][0]["evidence"] if e.get("by") == "spine"]
    return None


class ReplayTool(Tool):
    description = "replayed from a recording"

    def __init__(self, name: str, answers: dict[str, dict[str, Any]]):
        real = REAL[name]
        self.name, self.Args, self._answers = name, real.Args, answers
        self.max_output_tokens, self.keep = real.max_output_tokens, real.keep
        self.calls: list[str] = []  # keys, every attempt

    def run(self, args: Any) -> str:
        key = call_key(self.name, args.model_dump())
        self.calls.append(key)
        rec = self._answers.get(key)
        if rec is None:
            raise ToolError(ErrorKind.PERMANENT, f"not recorded: {self.name} {json.dumps(args.model_dump())}")
        if rec["ok"]:
            return rec["content"]
        raise ToolError(ErrorKind(rec["error_kind"]), rec["content"])


class ReplayPicker:
    def __init__(self, rec: Recording):
        self._pods = _pods_seen(rec)
        self.calls = 0

    def pods(self, target: Target) -> list[PodInfo]:
        self.calls += 1
        return self._pods


def replay_tools(rec: Recording) -> dict[str, ReplayTool]:
    answers: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in REAL}
    for e in rec.evidence:
        answers[e["tool"]][call_key(e["tool"], e["args"])] = e
    return {name: ReplayTool(name, a) for name, a in answers.items()}


def replay_registry(tools: dict[str, Tool]) -> ToolRegistry:
    return ToolRegistry(list(tools.values()), namespaces=NAMESPACES)


def fidelity(recordings: list[Recording]) -> list[str]:
    """Faults whose replayed spine does not reproduce the recorded calls and results."""
    bad = []
    for rec in recordings:
        log = EvidenceLog()
        run_spine(rec.alert["labels"], replay_registry(replay_tools(rec)), ReplayPicker(rec), log)
        got = [(e.tool, call_key(e.tool, e.args), e.ok, e.content) for e in log]
        want = [(e["tool"], call_key(e["tool"], e["args"]), e["ok"], e["content"]) for e in rec.evidence]
        if got != want:
            bad.append(rec.fault_id)
    return bad


_POD_REGEX = re.compile(r'pod=~"([^"]*)"')


def _pods_seen(rec: Recording) -> list[PodInfo]:
    logs = [e["args"] for e in rec.evidence if e["tool"] == "get_pod_logs"]
    if not logs:
        return []
    first = logs[0]
    previous = any(a.get("previous") for a in logs)
    if first.get("container"):  # the spine names the container only when the pod has several
        restarts = {first["container"]: 1 if previous else 0, "~other": 0}
    else:
        restarts = {rec.alert["labels"].get("container") or "main": 1 if previous else 0}
    worst = PodInfo(first["pod"], False, restarts)
    names = {first["pod"]}
    for e in rec.evidence:
        m = _POD_REGEX.search(e["args"].get("query") or "") if e["tool"] == "prometheus_query" else None
        if m:
            names |= {n.replace("\\\\.", ".") for n in m.group(1).split("|")}
    return [worst, *(PodInfo(n, True, {"main": 0}) for n in sorted(names - {first["pod"]}))]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.replay", description="Stage 4's replay recordings")
    ap.add_argument("--pin", action="store_true", help="pin the current spine's latest recordings")
    args = ap.parse_args(argv)
    spine = spine_fingerprint()
    if args.pin:
        chosen = pin()
        print(f"pinned {len(chosen)} recordings for spine {spine} in {PINS.name}")
        return 0
    state = "pinned" if is_pinned(spine) else "unpinned (latest records)"
    for r in load_recordings():
        print(f"{r.fault_id:<28} {r.record}")
    print(f"spine {spine}: {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
