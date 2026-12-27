"""Fault harness CLI.

    python -m faults list                 the library, by class and tier
    python -m faults check                validate library.yaml and every manifest (no cluster)
    python -m faults baseline             is the patient healthy right now?
    python -m faults inject <id>          inject and wait for its alert; leaves it running
    python -m faults cleanup <id>         undo an injection (also after a crash)
    python -m faults run <id>... | --all [--spine | --agent N]
                                          inject, capture the alert, (run the spine, or the
                                          whole agent N times), clean up, record
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime

from agent.resilience import QuotaExhausted
from faults.cluster import ClusterError, Kubectl
from faults.runner import (
    baseline_problems,
    capture_alert,
    cleanup,
    inject,
    run_fault,
    wait_for_baseline,
)
from faults.spec import load_library


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m faults")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("check")
    sub.add_parser("baseline")
    for name in ("inject", "cleanup"):
        sub.add_parser(name).add_argument("fault_id")
    run = sub.add_parser("run")
    run.add_argument("fault_ids", nargs="*")
    run.add_argument("--all", action="store_true")
    run.add_argument("--spine", action="store_true",
                     help="run the agent's fixed spine on each captured alert and record its evidence")
    run.add_argument("--agent", type=int, metavar="N", default=0,
                     help="run the whole agent N times on each captured alert (model and policy from AGENT_*)")
    args = p.parse_args(argv)

    lib = load_library()
    if args.cmd == "list":
        for f in lib.faults:
            print(f"{f.id:<28} {f.fault_class:<20} {f.difficulty:<7} {f.alert.name}")
        return 0
    if args.cmd == "check":
        for f in lib.faults:
            f.manifest()
        print(f"{len(lib.faults)} faults, all manifests valid")
        return 0

    k = Kubectl()
    try:
        if args.cmd == "baseline":
            problems = baseline_problems(k)
            print("healthy" if not problems else "\n".join(problems))
            return 0 if not problems else 1
        if args.cmd == "inject":
            fault = lib.get(args.fault_id)
            wait_for_baseline(k)
            injected = datetime.now(UTC)
            inject(k, fault)
            alert = capture_alert(k, fault, injected)
            print(json.dumps(alert, indent=2) if alert else f"no {fault.alert.name} alert within {fault.alert.timeout}")
            print(f"fault still injected: python -m faults cleanup {fault.id}")
            return 0 if alert else 1
        if args.cmd == "cleanup":
            cleanup(k, args.fault_id)
            return 0
        if args.cmd == "run":
            faults = lib.faults if args.all else [lib.get(i) for i in args.fault_ids]
            hook = None
            if args.agent:
                from faults.agent_hook import make_agent_hook
                hook = make_agent_hook(runs=args.agent)
            elif args.spine:
                from faults.spine_hook import make_spine_hook
                hook = make_spine_hook()
            failed = []
            for fault in faults:
                try:
                    record = run_fault(k, fault, hook)
                except QuotaExhausted as e:  # run_fault cleaned up before this got here
                    print(f"\nstopped at {fault.id}: {e}")
                    failed.append(fault.id)
                    break
                if not record.get("alert") or not record.get("baseline_restored"):
                    failed.append(fault.id)
            print(f"\n{len(faults) - len(failed)}/{len(faults)} produced their alert and restored the baseline")
            if failed:
                print("failed: " + ", ".join(failed))
            return 0 if not failed else 1
    except ClusterError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
