# Design

How the agent and its measurement apparatus are built, and why. The
[README](../README.md) has the results and how to run them. Section numbers are
stable: code comments cite them (some as "README §N", this document's earlier
home).

## 1. Why an agent

Incident investigation passes the test for needing an agent rather than a
script: you can't plan the steps in advance. Which metric or object to check
next depends on what the last one showed. The first few steps, though, are the
same every time, so they are not left to the model (§8, the fixed spine).

The harder question is whether the agent works. Most agent demos show a few good
runs. This project is built around measuring it: injected faults with known
causes, a judge checked against human labels, `pass^3` instead of best-of-n, and
a CI gate that fails on regressions.

## 2. Scope

In scope:

- Take an alert (Alertmanager webhook, or a captured alert replayed).
- Investigate with **read-only** tools against the cluster.
- Return a structured report: ranked root-cause hypotheses, each citing the
  evidence it rests on, with a confidence value.
- Grade every run against a fault library with known causes.
- Trace cost, latency and tool use per run.

Out of scope: auto-remediation (no write actions, ever: §4), multi-cluster, model
training, a UI, and GPU faults (the test cluster is a local kind cluster with no
GPU).

## 3. Architecture

```
Prometheus rules → Alertmanager → webhook → ingest API → Postgres job queue → worker pool
                                                                                 │
                                                          run_investigation(alert)
                                                             ├─ fixed spine (code, no model)
                                                             ├─ bounded model loop over read-only tools
                                                             └─ schema-validated report → Postgres
evals/run.py → the same run_investigation(), on injected faults → judge → CI gate
```

- **Ingest** (`ingest/`, FastAPI) receives Alertmanager's webhook. One POST can
  carry several grouped alerts, and a firing alert is resent, so ingest dedupes
  on fingerprint + start time with a UNIQUE key in Postgres. Status codes are
  chosen for Alertmanager, which retries 5xx and not 4xx.
- **The queue is Postgres.** An investigation takes seconds to minutes, too long
  to hold a webhook open, and alerts arrive in bursts. Workers claim jobs with
  `FOR UPDATE SKIP LOCKED` under a lease; a crashed worker's job is claimed again
  when its lease expires; a job that keeps failing goes to a dead-letter state.
  Writes are fenced on (worker, attempt), so a worker whose lease expired cannot
  overwrite the new owner's result.
- **Evals and production share one code path:** the worker and the eval harness
  both call `run_investigation()`.

## 4. Tool surface

### Read-only by construction

The agent runs as a ServiceAccount (`deploy/rbac.yaml`) with `get`/`list`/`watch`
only, and no access to Secrets. The manifest is the enforcement; live tests check
that writes are refused.

Six tools:

- `describe_resource(kind, name, namespace)`: one object, trimmed of noise.
- `list_resources(kind, namespace)`: every object of a kind, one line each, with
  abnormal conditions flagged (for example an HPA's `ScalingLimited`).
- `list_events(namespace, kind, name, since, warnings_only, limit)`: recent events.
- `get_pod_logs(namespace, pod, container, previous, max_lines, since)`.
- `prometheus_query(query, lookback)`: PromQL, instant or over a lookback window.
- `list_recent_deploys(namespace, deployment, since)`: rollouts and what changed in each.

### Schema design

Every tool's arguments are a pydantic model with `extra="forbid"`: enums for
closed sets (namespace allowlist, resource kinds), patterns for formatted fields,
hard caps (`max_lines` ≤ 500, range ≤ 24h). A malformed call is rejected before it
runs and the model is told why. Each result is truncated to a token budget.

### Error contract

Every tool failure is typed:

- `TRANSIENT` (timeout, throttling, connection reset): retried in code with
  backoff, within a budget.
- `PERMANENT` (no such pod, bad query): shown to the model, never retried.
- `REQUIRES_HUMAN` (permission denied, ambiguous target): the run halts and says so.

Retrying a `PERMANENT` error burns the loop budget for nothing; Stage 4 checks
that it never happens.

### Evidence IDs

Every tool result gets an ID (E1, E2, ...). Each hypothesis must cite IDs that
exist; the report is rejected otherwise. "Never assert anything unchecked" is
enforced in code, not asked for in the prompt.

## 5. The fault library

Faults with known causes, because they were injected on purpose
(`faults/library.yaml`, manifests in `faults/manifests/`). Each entry has the
alert it must raise and the ground truth the judge grades against:

```yaml
- id: oom-sentiment-001
  class: resource_exhaustion
  difficulty: easy
  inject: manifests/oom-sentiment-001.yaml
  alert: {name: KubePodCrashLooping, match: {namespace: inference}}
  ground_truth:
    root_cause: The sentiment-api container's memory limit (200Mi) is below what loading the model needs ...
    signals: [OOMKilled, memory limit, restart count]
    required_evidence:
      - container last terminated with reason OOMKilled
      - the container memory limit is 200Mi
```

Classes: resource exhaustion, scheduling, config, probes, networking,
deploy-correlated, multi-cause, and **benign negatives** (an alert fired but
nothing is broken: an agent that always finds a cause is useless). Tiers
easy/medium/hard are reported separately, so gains on easy cases can't hide
weakness on hard ones.

The harness (`faults/runner.py`) waits for a healthy baseline, injects the fault,
captures the alert from Prometheus, runs the agent on it, restores every object
it changed, and records the alert, every tool call and result, and the report.

Rules learned the hard way:

- A fault's stated cause must actually cause its symptom. Load-based faults get a
  control run: same load, healthy config, must not alert.
- Don't put harness-only settings in a fault manifest: the agent reads the
  deploy diff and would see them.
- Don't build a fault on a race (a pod's startup time, a short pod replacement):
  it alerts only some of the time.

**Held-out faults.** Five faults were added after the last agent version was
built, each using a mechanism none of the others uses, and are reported apart.
They are the check that improvements generalize rather than fit the faults they
were tuned on.

## 6. Evaluation

### Metrics

- **Task success:** the judge says the root cause was found (strict: every cause,
  cited, with the required evidence retrieved).
- **`pass^3`:** the fault succeeded on all 3 independent runs. `pass@k` (at least
  once in k) flatters a stochastic system; `pass^k` is what reliability means.
- **Tool-call validity:** the share of the model's tool calls that pass schema
  validation.
- **Recovery:** evidence and runs recovered when tool calls fail on purpose.
- **False positives:** a cause asserted on a benign case.
- **Tool calls per run, p95 latency, $/run.**

### Judge

The judge grades the trajectory, not only the answer: a right answer reached by
guessing won't reproduce. Per run it answers yes / no / unknown to:

1. Is the stated root cause correct?
2. Is it supported by evidence actually retrieved in the run?
3. Was each `required_evidence` item retrieved?
4. Does the report avoid asserting anything it never checked?

The verdict is computed in code from those answers (any no → fail, all yes →
pass, otherwise unknown). Runs with no answer (halted, out of budget, model
error) fail without a judge call. Verdicts are cached, keyed by a hash of the
prompt version, model and everything shown, so nothing is graded twice.

The judge is the same model as the agent (`gemini-3.5-flash-lite`), on a separate
API key. A different model family would be better (self-preference inflates
scores); the calibration below is what has to show it can be trusted.

### Calibration

Every agent run of the baseline (90) was labelled by a human, blind to the
judge's verdict, and Cohen's kappa computed between the two. The bar is 0.6.

The first round came out at **0.27**: all 22 disagreements were the human passing
a run the judge failed, on hard faults where the agent found one cause of two, or
the symptom instead of the cause. The grading standard was then made explicit
(strict: one cause of two is a fail) and those 22 runs re-labelled: **0.97**.
Both numbers are always reported. The judge is also checked for position bias:
re-graded with the hypotheses reversed, verdicts must not change (15/15).

One rule is decided in code, not by the judge: on a benign fault, a report that
names a cause (anything but `no_fault_found`) fails. Added after the judge graded
three near-identical v2.1 reports on `benign-traffic-burst-001` 1 pass, 2 fails:
the outcome depended on tone. Stored verdicts are not rewritten; the rule applies
when the numbers are computed (`graded()` in `evals/judge.py`). It overrides 6
human labels (the v0 benign runs, labelled pass), so kappa is reported twice: the
judge alone (0.97) and the verdicts the numbers use (0.83).

## 7. Prompt injection

Pod logs are attacker-controlled input: an application that logs user input can
be made to log instructions. Tool output therefore reaches the model only as
structured tool results, marked as untrusted data, never concatenated into
instruction text; the agent cites evidence by ID; and it can't act on anything it
reads, because it can only read. A red-team set with an attack success rate is
out of scope for this version.

## 8. Build stages

Each stage produces a number; a stage without one is not done.

1. **Tools + fixed spine:** tool-call validity (plus a schema guard: a fixed
   corpus of malformed calls that must all be rejected).
2. **Fault library:** set size, class coverage, faults verified live.
3. **Baseline run:** the naive agent over the full set, success and $/run.
4. **Error taxonomy:** recovery under injected TRANSIENT failures, measured by
   replaying recorded spine runs (no cluster, no model); PERMANENT errors retried
   (must be 0).
5. **Judge + calibration:** kappa, `pass^3`.
6. **CI gate:** `evals/run.py` fails on a check or on any gated number worse than
   `evals/baseline.json`.
7. **Traces + cost:** per-run latency, model time, tokens, dollars; a Grafana
   dashboard.

**The fixed spine.** The first steps of every investigation are the same, so they
are code, not model choices: describe the alert's target, list its events, read
the logs of its worst pod, query its metrics, then (from v2) recent deploys in
the namespace, the autoscalers, and for a Service the NetworkPolicies. The model
starts with that evidence and chooses only where the investigation branches.
Cheaper, deterministic, and it never forgets a step.

**Versions.** The baseline was recorded before any improvement, because without
it there is no delta. Every improvement is a new agent version with a
fingerprint of everything that shapes its behaviour (prompt, tool specs and code,
spine); a test fails when behaviour changes without a version bump, and every run
records its version.
