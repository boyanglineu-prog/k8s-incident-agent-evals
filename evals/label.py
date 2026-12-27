"""Human labels for judge calibration (Stage 5). Run it yourself, in a terminal:

    .venv/bin/python -m evals.label            # label runs you have not labeled yet
    .venv/bin/python -m evals.label --stats    # how many labeled, and kappa so far

Each case shows the fault's ground truth, the agent's report and the evidence it
retrieved. You answer pass / fail / unknown with the same rubric as the judge
(right cause, supported by evidence, required evidence retrieved, nothing
asserted unchecked). The judge's verdict is NOT shown, so your label is
independent. Labels go to evals/calibration/labels.jsonl; they are the
reference the judge is measured against, so they must come from a person, never
from a model (CLAUDE.md).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

from evals.judge import Case, agent_cases, stored
from evals.kappa import cohen_kappa
from faults.spec import load_library

LABELS = Path(__file__).resolve().parent / "calibration" / "labels.jsonl"
CHOICES = {"p": "pass", "f": "fail", "u": "unknown"}


def case_id(c: Case) -> str:
    return f"{c.fault.id}/{c.record}/run{c.index}"


STANDARD = (
    "Standard (strict, user decision 2026-12-27): pass only if the report would send an on-call engineer to "
    "the real fix: every root cause found (one of two causes, or the surface symptom instead of the cause "
    "behind it, is a fail), backed by cited evidence, and every required evidence item retrieved."
)


def load_labels(path: Path = LABELS, *, first: bool = False) -> dict[str, str]:
    """Each case's latest label; with first=True its first (blind) label, before any review."""
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            if not (first and row["case"] in out):
                out[row["case"]] = row["label"]
    return out


def show(c: Case) -> None:
    gt = c.fault.ground_truth
    r = c.run["report"]
    print("\n" + "=" * 100)
    print(f"{case_id(c)}   ({c.fault.fault_class}, {c.fault.difficulty})")
    print("\nGROUND TRUTH\n" + textwrap.fill(gt.root_cause, 100))
    print("required evidence:\n" + "\n".join(f"  - {x}" for x in gt.required_evidence))
    print(f"\nREPORT  status={r['status']}  stop={c.run['stop']}\n" + textwrap.fill(r["summary"], 100))
    for i, h in enumerate(r.get("hypotheses") or [], 1):
        print(f"  {i}. ({h['confidence']}) {h['cause']}  cites {', '.join(h['evidence'])}")
    print(f"\nEVIDENCE ({len(c.run['evidence'])} items; first 600 chars of each)")
    for e in c.run["evidence"]:
        status = "ok" if e["ok"] else f"ERROR {e['error_kind']}"
        print(f"-- [{e['id']}] {e['tool']} {json.dumps(e['args'], sort_keys=True)[:120]} -> {status}")
        print(textwrap.indent(e["content"][:600], "   "))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Label agent runs for judge calibration.")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--disagreements", action="store_true",
                    help="re-label the runs where your label and the judge's verdict differ (verdict still hidden)")
    args = ap.parse_args(argv)
    cases = agent_cases(load_library().faults)
    labels = load_labels()

    pairs = [(stored(c).verdict, labels[case_id(c)]) for c in cases
             if case_id(c) in labels and stored(c) and not stored(c).error]
    print(f"{len(labels)} labeled; {len(pairs)} with a judge verdict; "
          f"kappa {cohen_kappa(pairs):.2f}" if len(pairs) >= 2 else f"{len(labels)} labeled")
    if args.stats:
        return 0

    # Stable shuffled order, so any first 20-30 labels span many faults and tiers (library
    # order would give mostly the easy faults at the top, and a skewed kappa).
    if args.disagreements:
        todo = [c for c in cases if case_id(c) in labels and (v := stored(c)) and not v.error
                and v.verdict != labels[case_id(c)]]
    else:
        todo = [c for c in cases if case_id(c) not in labels]
    todo.sort(key=lambda c: hashlib.sha256(case_id(c).encode()).hexdigest())
    print("\n" + textwrap.fill(STANDARD, 100))
    print(f"\n{len(todo)} runs to label. Answer p(ass) / f(ail) / u(nknown), s(kip), q(uit).")
    LABELS.parent.mkdir(parents=True, exist_ok=True)
    for c in todo:
        show(c)
        while (ans := input("\nyour label [p/f/u/s/q]: ").strip().lower()) not in (*CHOICES, "s", "q"):
            pass
        if ans == "q":
            break
        if ans == "s":
            continue
        note = input("note (optional): ").strip()
        with LABELS.open("a") as f:
            f.write(json.dumps({"case": case_id(c), "label": CHOICES[ans], "note": note,
                                "round": "review" if args.disagreements else "blind",
                                "at": datetime.now(UTC).isoformat(timespec="seconds")}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
