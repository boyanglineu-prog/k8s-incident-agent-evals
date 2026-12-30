# k8s-incident-agent-evals

A read-only agent that takes a Kubernetes alert and returns ranked root-cause
hypotheses, each citing evidence it actually retrieved, and the measurement
apparatus that shows how well it works: a library of injected faults with known
causes, an LLM judge calibrated against human labels, `pass^3`, a CI regression
gate, and cost and latency tracing.

![Demo: the agent investigates a NetworkPolicy fault](docs/demo.gif)

*A replay of a recorded v2 run (`scripts/demo.py`, no API calls): the alert, the
fixed spine (E1-E9), the tools the model chose (E10-E16), the report citing its
evidence, and the judge's verdict.*

**The measurement is the point.** Every number below is printed by one command,
`python -m evals.run`, from recorded runs. Nothing is typed in by hand.

## Results

All runs use `gemini-3.5-flash-lite` for both the agent and the judge, 3
independent runs per fault, and a strict standard: a run passes only if it finds
every root cause, cites the evidence for it, and retrieved each required
evidence item. On a benign alert (nothing to fix) it passes only if it says so:
reporting a cause there fails in code, whatever the wording.

**On the 30-fault library** (v0 = the naive baseline, v2 = the best version measured):

- Task success: **56/90 (62.2%) → 77/90 (85.6%)**
  - easy: 24/24 → 24/24
  - medium: 30/33 → 30/33
  - hard: **2/33 → 23/33**
- `pass^3` (all 3 runs of a fault passed): 18/30 → 24/30 faults
- False positives on benign alerts: 6/6 → 4/6 runs
- $/run at list price: $0.0084 → $0.0082
- p95 wall time per run: 23.9s → 28.5s

**On 5 held-out faults**, added after v2 was built and never used to tune it,
each with a mechanism no other fault uses:

- Task success: **8/15 (53%) → 13/15 (87%)**
- `pass^3`: 2/5 → 3/5 faults

The gain is almost all in the hard tier and it holds on unseen faults, so it's not an
artefact of tuning on the test set. One held-out v2 pass is a known judge error
(the report blames the image, not the pull policy), so strictly it's 12/15.

**v2.1** (the code on `main`) adds the Kubernetes kinds v2's model kept asking for
(LimitRange, ClusterRole, ClusterRoleBinding) and lets `list_resources` span all
namespaces. It raised tool-call validity from **88.0% to 95.5%** without changing
task success (76/90 vs 77/90, `pass^3` 25/30 vs 24/30), at $0.0098/run and 28.5s
→ 34.2s p95. On the 4 held-out faults it wasn't tuned on: 11/12.

**Judge calibration:** Cohen's kappa between the judge and human labels on all 90
baseline runs is **0.97**, after the grading standard was made explicit. The
first, blind round was **0.27**. See
[Design §6](docs/design.md#6-evaluation) for what changed. The benign rule above
was added later, after the judge graded three near-identical benign reports 1 pass
and 2 fails; it overrides 6 of those human labels, so the verdicts the numbers use
agree with the labels at kappa **0.83**. The judge's verdict
doesn't change when the order of hypotheses is reversed (15/15).

**Reliability:** live runs on 10 faults, with 30% of tool-call attempts failing on
purpose (the same failures for both policies):

- With the retry policy: **10/10** runs found the cause, using 2.3 model calls and $0.0073 per run.
- Without it: 9/10, using 4.7 model calls and $0.0166 per run. One run spent its whole budget
  re-asking for failed tools.
- The same faults with no failures: 30/30.

Replaying recorded investigations with the same failure rate, the retry policy recovers 97.1%
of the evidence (65.9% without it), and PERMANENT errors are never retried (0 of 4).

**CI gate:** a deliberate regression, retrying PERMANENT tool errors
([PR #1](https://github.com/boyanglineu-prog/k8s-incident-agent-evals/pull/1)), was blocked
([failed run](https://github.com/boyanglineu-prog/k8s-incident-agent-evals/actions/runs/52433351791)).
It was caught twice. The unit tests for the retry rule failed in CI, and the eval gate flagged
`stage4.permanent_retried: 0 -> 4` and lower evidence recovery against `evals/baseline.json`.

**Tool calls:** 95.5% of v2.1's tool calls pass schema validation (v2: 88.0%, v0: 94.9%).
The invalid ones are rejected before they run, and the model is told why.

## What a run looks like

An alert fires (`PatientServiceFailing`, service `model-server`). The agent:

1. **Runs a fixed spine of read-only calls (code, no model).** It describes the
   alert's target, lists its events, reads its worst pod's logs, and queries its
   metrics. Then it checks recent deploys, autoscalers and NetworkPolicies.
   Each result gets an evidence ID (E1, E2, ...).
2. **Lets the model investigate from there** with the same six tools, within
   hard caps on tool calls, tokens and wall time.
3. **Submits a report:** ranked hypotheses, each citing evidence IDs. The code
   rejects a citation of evidence that was never retrieved.

A real v2 report (`faults/recorded/netpol-ingress-001/20261228T205128.json`, abridged):

```
status: root_cause_found
1. NetworkPolicy inference/model-server-ingress restricts ingress traffic to only pods with
   label app=sentiment-api, blocking external clients and synthetic requests to Service
   inference/model-server.                         confidence 0.95, evidence E11, E15
   E11  describe_resource NetworkPolicy inference/model-server-ingress
   E15  prometheus_query  probe and scrape success in inference, last 30m
```

## How it's built

```
Prometheus rules → Alertmanager → webhook → ingest API → Postgres job queue → worker pool
                                                                                 │
                                                          run_investigation(alert)
                                                             ├─ fixed spine (code, no model)
                                                             ├─ bounded model loop over 6 read-only tools
                                                             └─ schema-validated report → Postgres
evals/run.py → the same run_investigation(), on injected faults → judge → CI gate
```

- **Read-only, enforced:** the agent's ServiceAccount can only `get`, `list` and
  `watch`, and has no access to Secrets.
- **Strict tool schemas:** extra fields are rejected, closed sets are enums, and
  there are hard caps (`max_lines` ≤ 500, range ≤ 24h). Each result is truncated
  to a token budget.
- **Typed errors:**
  - `TRANSIENT` is retried with backoff;
  - `PERMANENT` is shown to the model and never retried;
  - `REQUIRES_HUMAN` halts the run.
- **Untrusted input:** pod logs can contain attacker-written text. Tool output
  reaches the model only as structured tool results marked as untrusted data,
  never as instructions.
- **Durable runtime:**
  - ingest dedupes resent alerts;
  - workers claim jobs with `SKIP LOCKED` under a lease;
  - failed jobs are retried with backoff, then go to a dead-letter state;
  - writes are fenced, so a worker whose lease expired can't overwrite the new
    owner's result.
- **Versioned agent:** every run records the agent version and a fingerprint of
  its prompt, tools and spine. A test fails if behaviour changes without a
  version bump.

Full design: [docs/design.md](docs/design.md).

## The test cluster

The faults run against a "patient", a small inference platform on a local
[kind](https://kind.sigs.k8s.io/) cluster:

- **sentiment-api:** DistilBERT behind FastAPI, scaled by an HPA.
- **model-server:** llama.cpp serving Qwen2.5-0.5B on CPU, scaled by a custom
  Go operator (`scaler-controller`).
- **probe:** a synthetic client that calls both services, so faults that break
  traffic but not pods still raise an alert.
- **Monitoring:** kube-prometheus-stack (Prometheus, Alertmanager, Grafana).

The fault classes (35 faults, tiered easy / medium / hard):
- resource exhaustion
- scheduling
- config
- probes
- networking
- deploy-correlated (a specific rollout broke it)
- multi-cause (two faults at once)
- benign negatives (an alert fired but nothing is broken)

Each fault is injected on a healthy baseline, raises a real alert, and is fully
undone afterwards.

## Run it

**The eval suite, no cluster and no API key needed.** It replays the recorded
runs and stored verdicts:

```bash
uv venv --python 3.13 .venv && uv pip install -e '.[dev]'
.venv/bin/python -m evals.run        # prints every number above; non-zero exit on a regression
.venv/bin/python -m pytest -q        # tests (cluster- and Postgres-backed ones skip)
```

CI (`.github/workflows/evals.yaml`) runs lint, the tests and the eval suite on
every pull request. It fails if any gated number is worse than
`evals/baseline.json`.

**The live stack** needs Docker (about 8 GB of memory), kind, kubectl, helm and Go:

```bash
scripts/dev-cluster.sh up       # kind cluster + monitoring + the patient (downloads a 400 MB model once)
scripts/deploy-agent.sh         # Postgres, ingest, worker; points Alertmanager at the agent
.venv/bin/python -m faults list
.venv/bin/python -m faults run dns-001                    # inject, capture the alert, clean up, record
```

**The agent on live faults** needs a Gemini API key. It works with any
OpenAI-compatible endpoint, via `AGENT_LLM_BASE_URL` and `AGENT_LLM_MODEL`:

```bash
kubectl --context kind-agent-dev -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 19090:9090 &
AGENT_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai \
AGENT_LLM_MODEL=gemini-3.5-flash-lite AGENT_LLM_API_KEY=... \
  .venv/bin/python -m faults run --agent 3 netpol-ingress-001
JUDGE_LLM_BASE_URL=... JUDGE_LLM_MODEL=... JUDGE_LLM_API_KEY=... .venv/bin/python -m evals.judge
```

The Grafana dashboard "Incident agent: cost and latency" (`deploy/agent/dashboard.yaml`)
shows p95 latency, $/run, tokens, tool calls and stop reasons from the worker's
metrics.

## Repo layout

```
agent/            the agent: run_investigation() (loop.py), spine, tools, typed errors, evidence IDs, versions
ingest/           webhook server: auth, dedupe, Postgres queue
worker/           job workers: claim, lease, retry, dead-letter; Prometheus metrics
faults/           fault library (library.yaml = ground truth, manifests/), harness, recorded runs
evals/            run.py (the whole suite), judge, kappa, replay + recovery, gate, judgments/, calibration/
patient/          the system under test: sentiment-api, model-server, scaler-controller, probe
deploy/           RBAC, the agent's runtime manifests, the Grafana dashboard, cluster values
docs/design.md    design and rationale
```

## Limitations

- **Same model as agent and judge.** A different model family would be a
  stronger judge; kappa against human labels is the check that it isn't simply
  agreeing with itself.
- **Small library.** The library has 30 tuning faults plus 5 held-out ones, on
  one small cluster. The held-out set is the honest number, and it's small.
- **No red team yet.** The defence against prompt injection is structural; there
  is no measured attack success rate yet.
- **CPU only.** No GPU faults, because the test cluster is local.
