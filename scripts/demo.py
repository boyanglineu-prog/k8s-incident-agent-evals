"""Replay one recorded agent run in the terminal, for the README demo.

Nothing is called: it prints a record from faults/recorded/ (alert, spine steps, the
model's tool calls, the report) and the judge's cached verdict, paced so it reads like
a live run.

    .venv/bin/python scripts/demo.py [FAULT_ID] [--record STEM] [--run N] [--speed X]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
B, DIM, RED, GRN, YEL, CYN, RST = "\033[1m", "\033[2m", "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[0m"


def latest_agent_record(fault: str) -> Path:
    for path in sorted((ROOT / "faults/recorded" / fault).glob("*.json"), reverse=True):
        inv = json.loads(path.read_text()).get("investigation") or {}
        if inv.get("kind") == "agent":
            return path
    sys.exit(f"no agent record for {fault}")


def short_args(args: dict) -> str:
    parts = [f"{k}={v}" for k, v in args.items() if v not in (None, False)]
    text = ", ".join(parts)
    return text if len(text) <= 90 else text[:87] + "..."


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("fault", nargs="?", default="netpol-ingress-001")
    p.add_argument("--record", help="record stem, e.g. 20261228T205128 (default: latest agent record)")
    p.add_argument("--run", type=int, default=1)
    p.add_argument("--speed", type=float, default=0.25, help="seconds per step")
    a = p.parse_args()

    path = (ROOT / "faults/recorded" / a.fault / f"{a.record}.json") if a.record else latest_agent_record(a.fault)
    rec = json.loads(path.read_text())
    inv = rec["investigation"]
    run = inv["runs"][a.run - 1]
    pause = lambda n=1: time.sleep(a.speed * n)

    labels = rec["alert"]["labels"]
    print(f"{RED}{B}ALERT{RST} {labels['alertname']}  {DIM}{labels.get('namespace', '')}/{labels.get('service') or labels.get('pod') or ''}{RST}")
    print(f"      {rec['alert']['annotations'].get('description', '')}")
    print(f"{DIM}agent {inv['version']} · {inv['model']} · read-only ServiceAccount{RST}\n")
    pause(4)

    print(f"{B}fixed spine{RST} {DIM}(no model){RST}")
    for e in run["evidence"]:
        if e["by"] == "model":
            continue
        print(f"  {CYN}{e['id']:>4}{RST} {e['tool']:<20} {DIM}{short_args(e['args'])}{RST}")
        pause()
    print(f"\n{B}model investigation{RST} {DIM}(bounded loop, 6 tools){RST}")
    pause(2)
    for e in run["evidence"]:
        if e["by"] != "model":
            continue
        mark = "" if e["ok"] else f" {RED}{e.get('error_kind')}{RST}"
        print(f"  {CYN}{e['id']:>4}{RST} {e['tool']:<20} {DIM}{short_args(e['args'])}{RST}{mark}")
        pause(3)

    report = run["report"]
    print(f"\n{B}report{RST}: {GRN}{report['status']}{RST}")
    for i, h in enumerate(report["hypotheses"], 1):
        cites = ", ".join(h["evidence"])
        print(f"  {i}. {h['cause']}\n     {DIM}confidence {h['confidence']:.2f} · cites {cites}{RST}")
        pause(3)

    j = ROOT / "evals/judgments" / a.fault / f"{path.stem}-run{a.run}.json"
    if j.exists():
        verdict = json.loads(j.read_text())["verdict"]
        color = GRN if verdict == "pass" else RED if verdict == "fail" else YEL
        print(f"\n{B}judge{RST}: {color}{verdict}{RST} {DIM}(rubric vs. ground truth in faults/library.yaml){RST}")
    tools = len(run["evidence"])
    print(f"{DIM}{tools} tool calls · {run['wall_s']:.1f}s · ${run['cost_usd']:.4f}{RST}")


if __name__ == "__main__":
    main()
