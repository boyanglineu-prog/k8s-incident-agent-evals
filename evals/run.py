"""One command for the whole eval suite: prints every reported number.

    .venv/bin/python -m evals.run                     # print every number, check, gate
    .venv/bin/python -m evals.run --update-baseline   # accept this run's numbers as the new baseline

Every number in the README must come from this output, never
typed in by hand. Each build stage adds its section and its gated metrics.
Exit status is non-zero when a check that must hold does not, or when a gated
metric is worse than evals/baseline.json (the CI gate, evals/gate.py).
"""

from __future__ import annotations

import argparse
import statistics
import sys

from agent.loop import Limits
from agent.trace import trace
from agent.version import AGENT_VERSION, BASELINE_VERSION, KNOWN, spine_fingerprint
from evals import gate
from evals.baseline_run import AgentStats, agent_stats, p95
from evals.fault_library import FAULT_CLASSES, library_stats
from evals.gate import Metric
from evals.judge import agent_cases, agent_versions, graded, stored
from evals.kappa import cohen_kappa
from evals.label import case_id, load_labels
from evals.recovery import FAILURE_RATE, measure
from evals.replay import fidelity, is_pinned, load_recordings
from evals.tool_validity import schema_guard
from faults.spec import load_library


def stage1(m: dict[str, Metric]) -> bool:
    print("Stage 1: tools + fixed spine")
    guard = schema_guard()
    print(f"  schema guard, malformed calls rejected : {guard.rejected}")
    print(f"  schema guard, correct calls accepted   : {guard.accepted}")
    for category, rate in guard.by_category.items():
        print(f"    {category:<16} {rate}")
    for case in guard.leaks:
        print(f"  LEAK: {case.category}: {case.tool} {case.args}")
    for case, problems in guard.false_rejects:
        print(f"  FALSE REJECT: {case.tool} {case.args}: {problems}")
    faults = load_library().faults
    versions = agent_versions(faults) or [BASELINE_VERSION]
    for v in versions:
        calls = [c["valid"] for case in agent_cases(faults, version=v) for c in case.run.get("model_calls", [])]
        label = f"  tool-call validity rate ({v}, model)    "
        if calls:
            print(f"{label}: {sum(calls)}/{len(calls)} ({sum(calls) / len(calls):.1%})")
        else:
            print(f"{label}: n/a (no model tool calls recorded yet)")
    m["stage1.schema_guard.rejected"] = Metric(guard.rejected.value or 0.0, "higher")
    m["stage1.schema_guard.accepted"] = Metric(guard.accepted.value or 0.0, "higher")
    return not guard.leaks and not guard.false_rejects


def stage2(m: dict[str, Metric]) -> bool:
    print("Stage 2: fault library")
    st = library_stats()
    print(f"  set size                               : {st.size} faults ({st.negatives} benign negatives)")
    print(f"  class coverage                         : {st.classes_covered}/{len(FAULT_CLASSES)} classes")
    for cls, n in st.by_class.items():
        print(f"    {cls:<20} {n}")
    print("  tiers                                  : " + ", ".join(f"{t} {n}" for t, n in st.by_tier.items()))
    held = [f.id for f in load_library().faults if f.held_out]
    if held:
        print(f"  held-out (never used to tune the agent) : {len(held)}, reported apart in Stage 3")
    print(f"  verified live (alert fired, restored)  : {len(st.verified)}/{st.size}")
    if st.failed:
        print("    latest run failed: " + ", ".join(st.failed))
    if st.never_run:
        print(f"    never run: {len(st.never_run)}")
    m["stage2.faults"] = Metric(st.size, "higher")
    m["stage2.benign"] = Metric(st.negatives, "higher")
    m["stage2.classes"] = Metric(st.classes_covered, "higher")
    m["stage2.verified"] = Metric(len(st.verified), "higher")
    return not st.failed


def stage3(m: dict[str, Metric]) -> bool:
    print(f"Stage 3: baseline agent {BASELINE_VERSION} (recorded runs, stored verdicts; no API calls)")
    library = load_library().faults
    faults = [f for f in library if not f.held_out]  # the faults the agent was tuned on
    held_out = [f for f in library if f.held_out]
    st = agent_stats(faults)
    if not st.runs:
        print("  no agent runs recorded yet: python -m faults run --all --agent 3")
        return True
    _print_stats(st)
    print("  judge-human kappa                      : see Stage 5 (results reportable only at >= 0.6)")
    for v in agent_versions(faults):
        if v == BASELINE_VERSION:
            continue
        new = agent_stats(faults, version=v)
        ids = set(new.by_fault)
        print(f"Stage 3 improvement: {v} vs {BASELINE_VERSION} on the same {len(ids)} fault(s)")
        print("  " + ", ".join(sorted(ids)))
        for name, s_ in ((BASELINE_VERSION, agent_stats(faults, only=ids)), (v, new)):
            print(f"  -- {name}")
            _print_stats(s_)
    held_versions = [v for v in agent_versions(held_out) if agent_stats(held_out, version=v).runs]
    if held_out:
        print(f"Stage 3 held-out: {len(held_out)} fault(s) added after v2, never used to tune the agent")
        print("  " + ", ".join(f.id for f in held_out))
        if not held_versions:
            print("  no agent runs on them yet")
    for v in held_versions:
        seen = [f for f in held_out if f.tuned_from and _version_at_least(v, f.tuned_from)]
        unseen = [f for f in held_out if f not in seen]
        print(f"  -- {v}" + (f" (unseen: {len(unseen)}; tuned on: {', '.join(f.id for f in seen)})" if seen else ""))
        _print_stats(agent_stats(unseen, version=v))
        if seen:
            print(f"  -- {v}, tuned-on held-out fault(s), not evidence of generalization")
            _print_stats(agent_stats(seen, version=v))
    return True


def _version_at_least(v: str, floor: str) -> bool:
    order = list(KNOWN)
    return v in order and floor in order and order.index(v) >= order.index(floor)


def _print_stats(st: AgentStats) -> None:
    print(f"  model(s)                               : {', '.join(sorted(st.models))}")
    print(f"  faults run / runs                      : {st.faults_run} / {st.runs}")
    print(f"  graded                                 : {st.graded}/{st.runs} runs "
          f"(pass {st.passed}, fail {st.failed}, unknown {st.unknown})")
    if st.success_rate is not None:
        print(f"  task success (judge)                   : {st.passed}/{st.graded} ({st.success_rate:.1%})")
    tiers = [f"{t} {v.count('pass')}/{len(v)}" for t in ("easy", "medium", "hard") if (v := st.by_tier.get(t))]
    if tiers:
        print(f"  task success by tier                   : {', '.join(tiers)}")
    print(f"  pass^3 (every run of a fault passed)   : {st.pass_all}/{st.faults_fully_graded} faults fully graded")
    if st.benign_runs:
        print(f"  false positives (cause on benign)      : {st.benign_false_positive}/{st.benign_runs} benign runs")
    print(f"  tool calls per run (model's), mean     : {statistics.mean(st.tool_calls):.1f}")
    if st.costs:
        print(f"  $/run at list price, mean              : ${statistics.mean(st.costs):.4f}")
    if len(st.walls) >= 2:
        print(f"  wall time per run, p95                 : {p95(st.walls):.1f}s")


def stage5(m: dict[str, Metric]) -> bool:
    print("Stage 5: judge calibration (stored verdicts vs your labels; no API calls)")
    cases = agent_cases(load_library().faults)
    labels = load_labels()
    pairs = [(v.verdict, labels[case_id(c)]) for c in cases
             if case_id(c) in labels and (v := stored(c)) and not v.error]
    print(f"  human labels                           : {len(labels)} (target 20-30)")
    if len(pairs) >= 2:
        kappa = cohen_kappa(pairs)
        print(f"  judge-human Cohen's kappa              : {kappa:.2f} on {len(pairs)} runs "
              f"({'meets' if kappa >= 0.6 else 'below'} the 0.6 bar)")
        # What the numbers use: the judge plus the rules decided in code (benign = no_fault_found).
        gpairs = [(v.verdict, labels[case_id(c)]) for c in cases
                  if case_id(c) in labels and (v := graded(c)) and not v.error]
        print(f"  kappa, judge + rules in code           : {cohen_kappa(gpairs):.2f} on {len(gpairs)} runs "
              "(the verdicts the Stage 3 numbers use)")
    else:
        print("  judge-human Cohen's kappa              : n/a (label runs: python -m evals.label)")
    blind = load_labels(first=True)
    if blind != labels:  # some labels were revised in review: show the blind number too, never hide it
        bpairs = [(v.verdict, blind[case_id(c)]) for c in cases
                  if case_id(c) in blind and (v := stored(c)) and not v.error]
        changed = sum(blind[k] != labels[k] for k in blind)
        print(f"  kappa before review (blind labels)     : {cohen_kappa(bpairs):.2f} "
              f"({changed} label(s) changed in review)")
    flips = [(v.verdict, r.verdict) for c in cases
             if (v := stored(c)) and (r := stored(c, reverse=True)) and not v.error and not r.error]
    if flips:
        stable = sum(a == b for a, b in flips)
        print(f"  position bias: verdict stable reversed : {stable}/{len(flips)}")
    else:
        print("  position bias check                    : n/a (python -m evals.judge --bias-sample N)")
    return True


def stage4(m: dict[str, Metric]) -> bool:
    print("Stage 4: error taxonomy (spine replayed from faults/recorded/, no cluster)")
    recordings = load_recordings()
    if not recordings:
        print(f"  no recordings made by the current spine ({spine_fingerprint()}): record them with")
        print("  python -m faults run --all --spine (or an --agent run); the gated Stage 4 metrics are missing")
        return False
    pinned = is_pinned()
    print(f"  recordings (spine {spine_fingerprint()})         : {len(recordings)}, "
          + ("pinned in evals/stage4_recordings.json" if pinned
             else "UNPINNED (latest records; pin with python -m evals.replay --pin)"))
    bad = fidelity(recordings)
    print(f"  replay fidelity (recorded calls reproduced) : {len(recordings) - len(bad)}/{len(recordings)}")
    for fault in bad:
        print(f"    MISMATCH: {fault}")
    print(f"  injected TRANSIENT failures                 : {FAILURE_RATE:.0%} of call attempts")
    results = {name: measure(recordings, limits) for name, limits in (("baseline", Limits()),
                                                                         ("robust", Limits.robust()))}
    for name, r in results.items():
        print(f"  spine evidence recovered, {name:<8}          : {r.recovered}/{r.expected} "
              f"({r.evidence_rate:.1%}); runs fully recovered {r.runs_full}/{r.runs}; retries {r.retries}")
    robust = results["robust"]
    print(f"  PERMANENT errors retried (must be 0)        : {robust.permanent_retried} of {robust.permanent_seen}")
    _recovery_with_model()
    m["stage4.replay_fidelity"] = Metric((len(recordings) - len(bad)) / max(1, len(recordings)), "higher")
    m["stage4.robust.evidence_recovered"] = Metric(robust.evidence_rate, "higher")
    m["stage4.robust.runs_fully_recovered"] = Metric(robust.runs_full, "higher")
    m["stage4.permanent_retried"] = Metric(robust.permanent_retried, "lower")
    return (pinned and not bad and robust.permanent_retried == 0
            and robust.evidence_rate >= results["baseline"].evidence_rate)


def _recovery_with_model() -> None:
    """Task success of the newest version with runs under injected TRANSIENT tool failures
    (faults/agent_hook.py, AGENT_INJECT_RATE), per policy, next to its clean runs on the same faults.
    Not only the current version: a version bump must not hide the last measurement."""
    faults = [f for f in load_library().faults if not f.held_out]
    injected = agent_cases(faults, kind="agent_injected")
    label = "  recovery rate (task success, model runs)    :"
    if not injected:
        print(f"{label} n/a (no injected runs: AGENT_INJECT_RATE=0.3 python -m faults run --agent 1 ...)")
        return
    order = list(KNOWN)
    version = max({c.version for c in injected}, key=lambda v: order.index(v) if v in order else -1)
    cases = [c for c in injected if c.version == version]
    ids = {c.fault.id for c in cases}
    rate = cases[0].run.get("injected_rate")
    note = "" if version == AGENT_VERSION else f" (current is {AGENT_VERSION}, not measured this way)"
    print(f"{label} {version}{note}, {len(ids)} faults, {rate:.0%} of tool-call attempts fail (TRANSIENT)")
    for policy in ("baseline", "robust"):
        mine = [c for c in cases if c.run.get("policy") == policy]
        vs = [v.verdict for c in mine if (v := graded(c)) and not v.error]
        if vs:
            ts = [trace(c.run) for c in mine]
            costs = [x.cost_usd for x in ts if x.cost_usd is not None]
            print(f"    {policy:<8} under injected failures : {vs.count('pass')}/{len(vs)} ({vs.count('pass') / len(vs):.0%}); "
                  f"model calls/run {statistics.mean(x.model_calls for x in ts):.1f}, "
                  f"$/run {statistics.mean(costs) if costs else 0:.4f}, "
                  f"budget_exhausted {sum(x.stop == 'budget_exhausted' for x in ts)}")
    clean = agent_stats(faults, version=version, only=ids)
    if clean.graded:
        print(f"    clean runs, same faults           : {clean.passed}/{clean.graded} ({clean.success_rate:.0%})")


def stage7() -> None:
    """Cost and latency per run, from the recorded runs (agent/trace.py; the worker
    exports the same numbers to Prometheus for the Grafana dashboard)."""
    print("Stage 7: cost and latency (recorded runs, tuning faults; no API calls)")
    faults = [f for f in load_library().faults if not f.held_out]
    versions = [v for v in agent_versions(faults) if v in (BASELINE_VERSION, AGENT_VERSION)]
    if not versions:
        print("  no agent runs recorded yet")
        return
    for v in versions:
        ts = [trace(c.run) for c in agent_cases(faults, version=v)]
        walls = [t.wall_s for t in ts]
        costs = [t.cost_usd for t in ts if t.cost_usd is not None]
        model, other = sum(t.model_s for t in ts), sum(t.other_s for t in ts)
        spine = statistics.mean(sum(n for (_, by, _), n in t.tool_calls.items() if by == "spine") for t in ts)
        mine = statistics.mean(sum(n for (_, by, _), n in t.tool_calls.items() if by == "model") for t in ts)
        print(f"  -- {v}{' (baseline)' if v == BASELINE_VERSION else ' (current)'}: {len(ts)} runs")
        print(f"  wall time per run, p50 / p95           : {statistics.median(walls):.1f}s / {p95(walls):.1f}s")
        print(f"  time waiting for the model             : {model / max(1e-9, model + other):.0%} "
              f"(the rest: tools, retries, pacing)")
        if costs:
            print(f"  $/run at list price, mean / p95        : ${statistics.mean(costs):.4f} / ${p95(costs):.4f}")
        print(f"  tokens per run, mean (in / out)        : {statistics.mean(t.input_tokens for t in ts):,.0f}"
              f" / {statistics.mean(t.output_tokens for t in ts):,.0f}")
        print(f"  model calls per run, mean              : {statistics.mean(t.model_calls for t in ts):.1f}")
        print(f"  tool calls per run, spine / model      : {spine:.1f} / {mine:.1f}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--update-baseline", action="store_true",
                    help="write this run's gated numbers to evals/baseline.json")
    args = ap.parse_args(argv)

    metrics: dict[str, Metric] = {}
    ok = stage1(metrics)
    print()
    ok = stage2(metrics) and ok
    print()
    ok = stage3(metrics) and ok
    print()
    ok = stage5(metrics) and ok
    print()
    ok = stage4(metrics) and ok
    print()
    stage7()
    print()
    ok = check_gate(metrics, update=args.update_baseline) and ok
    return 0 if ok else 1


def check_gate(metrics: dict[str, Metric], *, update: bool) -> bool:
    print("Gate: against evals/baseline.json")
    if update:
        gate.save(metrics)
        print(f"  baseline updated: {len(metrics)} metrics written")
        return True
    if not gate.BASELINE.exists():
        print("  no baseline yet: run with --update-baseline")
        return False
    regressions = gate.compare(metrics, gate.load())
    print(f"  gated metrics                          : {len(metrics)}")
    for r in regressions:
        print(f"  REGRESSION {r}")
    print(f"  regressions                            : {len(regressions)}")
    return not regressions


if __name__ == "__main__":
    sys.exit(main())
