# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Status

`README.md` is the product spec. Built so far: the ingest server (`ingest/`), the agent's read-only RBAC (`deploy/rbac.yaml`), typed errors (`agent/errors.py`), the tool registry with evidence IDs (`agent/tools/base.py`, `agent/evidence.py`) the five tools (`agent/tools/`, settings `AGENT_*` in `agent/config.py`), the fixed spine (`agent/spine.py`), the fault library and harness (`faults/`), the model-agnostic Stage 3 pieces (`agent/llm.py`, `agent/report.py`, `agent/loop.py` with `run_investigation()`, tested with `ScriptedLLM`), and `evals/run.py` with the Stage 1, 2 and 4 numbers. Stage 4 (retries, circuit breaker, run caps, duplicate-call handling: `agent/resilience.py`, `Limits.robust()` in `agent/loop.py`) sits behind `AGENT_POLICY` (`robust` by default; `baseline` = `Limits()`, the naive Stage 3 agent, which must stay runnable because Stage 4 is measured against it). Its number without a model comes from replaying recorded spine runs (`evals/replay.py`, reproduces all recordings exactly), one record per fault pinned per spine fingerprint in `evals/stage4_recordings.json` so new fault runs don't move the gate; a new spine needs a deliberate `--pin`, and Stage 4 fails while unpinned with injected TRANSIENT failures (`evals/recovery.py`). The worker (`worker/`) is built, and the runtime (Postgres, ingest, worker in spine-only mode, Alertmanager's webhook) runs on kind: alerts flow end to end (`scripts/deploy-agent.sh`). The CI gate (Stage 6) is `.github/workflows/evals.yaml`: lint, tests (with a Postgres service), then `evals/run.py`, which fails on a check or on any gated number worse than `evals/baseline.json` (`evals/gate.py`). The Stage 3 baseline is recorded (2026-12-26: 30 faults x 3 runs, `AGENT_POLICY=baseline`) and judged (`evals/judgments/`); judge-human kappa 0.97 after the user's review under the strict standard (blind round 0.27; report both). A fresh blind round on new runs is the stronger check, planned for after the first improvement. Stage 7 (2026-12-28): `agent/trace.py` summarizes one run's cost and latency from its result (wall, model time, tokens, $, tool calls by caller); `evals/run.py` Stage 7 reports it per version from recorded runs, and the worker exports the same numbers (`worker/trace_metrics.py`, `agent_*` metrics) for the Grafana dashboard `deploy/agent/dashboard.yaml`. Not built yet: the model-backed Stage 4 recovery rate. The spec's Stage 1 metric (tool-call validity rate) counts *model* calls, so it reads n/a until Stage 3; until then Stage 1 reports the schema guard (a fixed corpus of malformed calls that must all be rejected, `evals/tool_validity.py`). The spec's one required entry point is `evals/run.py`: one command runs the whole eval suite and prints every reported number.

## Commands

```bash
uv venv --python 3.13 .venv && uv pip install -e '.[dev]'     # setup
.venv/bin/python -m pytest -q                                  # all tests (Postgres tests skip)
.venv/bin/python -m pytest -q tests/ingest/test_app.py -k dedupe   # one file / one test

# Postgres store tests: they drop and recreate their table, so use a throwaway DB only
docker run -d --rm --name ingest-test-pg -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=ingest_test postgres:16
INGEST_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/ingest_test .venv/bin/python -m pytest -q tests/ingest/test_postgres_store.py

# RBAC: static tests always run; live tests need the manifest applied to kind
kubectl --context kind-agent-dev apply -f deploy/rbac.yaml
RBAC_TEST_CONTEXT=kind-agent-dev .venv/bin/python -m pytest -q tests/rbac

# Tools against kind, as the agent's read-only identity (impersonation); needs Prometheus port-forwarded
kubectl --context kind-agent-dev -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 19090:9090
AGENT_TEST_CONTEXT=kind-agent-dev .venv/bin/python -m pytest -q tests/agent/test_tools_live.py

# The eval suite: one command, prints every reported number, non-zero exit on a failed check or a regression
.venv/bin/python -m evals.run
.venv/bin/python -m evals.run --update-baseline   # accept the current numbers (writes evals/baseline.json)
.venv/bin/python -m evals.replay [--pin]          # Stage 4's replayed records; --pin fixes them for the current spine
# Judge recorded agent runs (key 2; paced, daily cap, verdicts cached in evals/judgments/ so nothing is graded twice)
JUDGE_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai JUDGE_LLM_MODEL=gemini-3.5-flash-lite \
  JUDGE_LLM_API_KEY="$(sed -n 2p APIKey)" .venv/bin/python -m evals.judge [--fault ID] [--bias-sample N] [--dry-run]
.venv/bin/python -m evals.label      # the USER labels runs (interactive; never run it on their behalf)
.venv/bin/ruff check .                            # ruff pinned in dev deps; CI uses the same version

# Run the server (needs INGEST_DATABASE_URL, plus INGEST_TOKEN of 16+ chars or INGEST_AUTH_DISABLED=true)
.venv/bin/python -m ingest

# Run a worker (needs WORKER_DATABASE_URL, plus AGENT_LLM_* or WORKER_SPINE_ONLY=true). On the laptop
# against kind, as the agent's read-only identity:
WORKER_DATABASE_URL=... WORKER_SPINE_ONLY=true AGENT_KUBE_CONTEXT=kind-agent-dev \
  AGENT_KUBE_IMPERSONATE=system:serviceaccount:incident-agent:incident-agent \
  AGENT_PROMETHEUS_URL=http://127.0.0.1:19090 .venv/bin/python -m worker
```

## Local cluster and patient

```bash
scripts/dev-cluster.sh up        # kind cluster "agent-dev" + kube-prometheus-stack + metrics-server + patient
scripts/dev-cluster.sh status
scripts/dev-cluster.sh down      # delete the cluster
scripts/deploy-patient.sh        # rebuild images and redeploy only the patient
scripts/deploy-agent.sh          # rebuild the agent image; deploy Postgres, ingest, worker; point Alertmanager at ingest
(cd patient/scaler-controller && go test ./internal/controller/ -run PrometheusMetricsProvider)   # controller unit tests
```

- `patient/` is the EKS inference platform converted to kind; `patient/README.md` lists every change from EKS. Namespace `inference`: two Helm releases, `sentiment-api` (distilbert, HPA) and `model-server` (llama.cpp on CPU, replacing vLLM, plus its `ScalingPolicy`), the latter scaled by the Go `scaler-controller` on `llamacpp:requests_deferred`. The controller is deployed with `make deploy` (kubebuilder) before the charts, because `model-server` needs its CRD. Its watched namespace is the `--watch-namespace` flag, which must match its Role in `patient/scaler-controller/deploy/rbac-inference.yaml` (applied separately: `make deploy` would force it into `scaler-controller-system`).
- The model file lives in `.models/` on the Mac (git-ignored) and is mounted into the kind worker at `/models`. Pods never download it.
- `deploy-patient.sh` refuses to run unless kubectl's current context is `kind-agent-dev`, because the controller's Makefile deploys to the current context.
- No NVIDIA GPU locally: no DCGM metrics and no GPU faults.
- Namespace `probe`: a synthetic client (`patient/probe/probe.py`, stdlib only, mounted from a ConfigMap) calls both services and exports `probe_requests_total{target,outcome}` and latency. The `PatientServiceFailing` / `PatientServiceSlow` rules (`patient/probe/rules.yaml`) alert on it, labeled `namespace=inference, service=<svc>`. Without it, faults that break traffic but not pods raise no alert. `probe` is deliberately not on the agent's allowlist.
- Sized for an 8 GB, 8-CPU laptop: at most 2 replicas per service, liveness probes with 5s timeout and 6 failures (a 1s timeout caused a restart spiral under load that starved Prometheus). Thread counts are matched to CPU limits (`OMP_NUM_THREADS=1` for sentiment-api, llama.cpp `--threads 2`). Without that both services were throttled and the slow-alert baseline was noisy (p90 1–2.5s; now ~0.5s).
- Helm upgrades use `--force-conflicts`: the charts are the source of truth over fields last written by kubectl (fault cleanup restores objects with `kubectl replace`).

## Fault library (`faults/`)

```bash
.venv/bin/python -m faults list | check | baseline
.venv/bin/python -m faults inject <id>     # leaves it injected; then: cleanup <id>
caffeinate -i .venv/bin/python -m faults run <id>... [--spine]   # inject, capture alert, (run the spine on it), clean up, record
# Stage 3 data: the whole agent, N runs per live fault (harness reruns a run only on TRANSIENT model errors)
AGENT_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai AGENT_LLM_MODEL=gemini-3.5-flash-lite \
  AGENT_POLICY=baseline AGENT_LLM_USD_PER_MTOK_IN=0.30 AGENT_LLM_USD_PER_MTOK_OUT=2.50 \
  AGENT_LLM_API_KEY="$(sed -n 1p APIKey)" caffeinate -i .venv/bin/python -m faults run --all --agent 3
```

- `library.yaml` = ground truth (README §5 format, plus `alert`: the alert the fault must produce); `manifests/<id>.yaml` = patches / created objects / actions (`faults/spec.py`). The harness uses the admin kubeconfig and refuses any context but `kind-agent-dev`.
- Alerts are captured from Prometheus `/api/v1/alerts` once pending for `min_active` (default 60s), not after the rule's `for` (15m for most defaults). Labels are final by then.
- Cleanup restores snapshots with `kubectl replace`, deletes created objects, undoes taints/cordons, deletes the fault's ReplicaSets (or the next fault's `list_recent_deploys` shows them) and clears events in the patient namespaces. State is written before each change (`faults/.state/`), so `cleanup <id>` works after a crash.
- Each run writes `faults/recorded/<id>/<time>.json`; `evals/run.py` counts a fault as verified from its latest record.
- Don't put harness-only settings in a fault manifest (e.g. a shorter progress deadline): they show up in the deploy diff the agent reads. Put them in the baseline charts.
- A fault's stated cause must actually cause its symptom. Load-based faults need a control run (same load, healthy config, must not alert): `scaler-max-001` was dropped because the uncapped patient was just as slow under its load; `hpa-maxed-001` runs 4 clients (10-minute control on 2026-12-26: capped peak p90 2.45s and alerted, uncapped peak 1.08s and silent; at 6 clients the uncapped patient overloaded the node, starving Prometheus and the operator). Re-run a control when patient sizing changes; the control script is in `faults/control.py`.
- Don't build a fault on model-server's startup time: with the model file in page cache it is ready in under a second, otherwise ~30s, so a fault that races its startup alerts only some of the time. `liveness-aggressive-001` was moved to sentiment-api, whose start (torch import + model load) always takes seconds. Short pod replacements raise no alert at all (`KubeDeploymentReplicasMismatch` is suppressed while pods change), so `benign-pod-deleted-001` was replaced by `benign-traffic-burst-001` (2 clients maxing the HPA while p90 stays ~0.3s).
- `snapshot:` in a manifest lists objects the fault changes only indirectly (a controller rescaling a Deployment), so cleanup restores them too.
- Known patient bug, kept on purpose: scaler-controller cannot scale up from 0 replicas (no queue metric → error → requeue forever). `scaler-min-zero-001` relies on it.
- zsh does not word-split `$VAR`: pass fault ID lists with `xargs`.

## Agent versions (`agent/version.py`)

- Every run records `agent.version` (hand-bumped `AGENT_VERSION`) and a fingerprint of what shapes behaviour: system prompt, nudge, tool names/descriptions/schemas/budgets, the report tool, the spine's code. `KNOWN` pins each version's fingerprint; `tests/agent/test_version.py` fails on a behaviour change without a bump. Records without a version are v0, the frozen baseline.
- v1 (2026-12-27) adds a sixth tool, `list_resources(kind, namespace)` (one line per object), and Role, RoleBinding, ResourceQuota to `describe_resource`; the system prompt is unchanged (the model learns the tool from its spec). No RBAC change was needed.
- Measured so far (2026-12-27): v1 on the 10 v0-failing faults 10/30 vs v0 2/30 (selection bias: those faults were picked because v0 failed; clear causal win only netpol-ingress 0→3); v1.1 on hpa-maxed 1/3. v1.1 on all 30 faults (2026-12-27/28, hpa-maxed from the 12-27 check because it did not alert overnight): 71/90 (78.9%) vs v0 62/90, pass^3 21/30 vs 20/30, FP still 6/6, $0.0090/run; gains netpol 0->3, rbac 0->3, deploy-cpu-limit 0->2, deploy-watch-namespace 0->2, scaler-min-zero 0->1; losses hpa-maxed 2->1, benign-traffic-burst 3->2. Next: v2 on its branch.
- v2 (branch `v2`, 2026-12-27; user decisions: spine + prompt, benign must be reported as no fault): the spine adds context steps after the old ones (E1-E6 unchanged): `list_recent_deploys(namespace)` for every namespaced target, HPA + ScalingPolicy listings for Service/Deployment targets, NetworkPolicies for Service targets, run even when no pods are found. The prompt adds a "cause, not symptom" checklist (why is it in this state, what changed, a second cause, the request path) and allows no_fault_found only for an intended state shown by the evidence (no more "transient"). Records carry `spine_fingerprint`; Stage 4 replays only records made by the current spine (`V0_SPINE` for older ones), so on v2 Stage 4 is empty (gate fails: metrics missing) until v2 runs on the cluster; then update `evals/baseline.json` deliberately. Risk to keep in mind: tuning against the same 30 faults that measure it (no held-out set).
- v2 measured on all 30 faults (2026-12-28, agent key 3, judge key 4): 81/90 (90.0%) vs v1.1 71/90 vs v0 62/90; pass^3 26/30 (v1.1 21, v0 20); benign FP 4/6 (v0/v1.1 6/6); $0.0082/run; p95 28.5s; validity 88.7% (see BUGS.md). Still failing: dns 0/3, multi-oom-selector 0/3, multi-image-configmap 1/3, targetport 2/3.
- Held-out faults (`held_out: true` in `library.yaml`, added 2026-12-28 after v2): 5 faults with mechanisms no tuning fault uses, never used to tune the agent. `evals.run` keeps them out of the 30-fault numbers and reports them apart (Stage 3 held-out). Don't tune against them; once a version is changed because of them they stop being held out. v0 is run on them from a `git archive` of commit a69a86b (scratchpad copy with only these faults in its library), so v0 and the current version are compared on unseen faults.
- Held-out result (2026-12-28, judged on key 4): v0 8/15 (pass^3 2/5) -> v2 13/15 (pass^3 3/5): the v2 gain generalizes. One v2 pass is a known judge false pass (pullpolicy run 1, see BUGS.md), so 12/15 under the strict standard. v2 fails limitrange-001 once (budget_exhausted asking for LimitRange, a tool gap) and pullpolicy-always-001 at least once (blames the image, not the pull policy).
- Rejected model tool calls keep their arguments in the record (`model_calls[].args`, captured in `agent/loop.py`). Captured in the loop on purpose: `agent/tools/*.py` is in the version fingerprint, so a record-only change there would read as a behaviour change.
- Improvements are new versions (v1 = tools only, v2 = investigation behaviour; measured separately, user decision 2026-12-27). `evals.run` reports v0 for all faults, then each newer version next to v0 on the same faults. The judge grades every version's latest record per fault.

## Judge and calibration (`evals/judge.py`, `evals/label.py`)

- Rubric (README §6): root cause correct, supported by cited evidence, each required_evidence item retrieved, no unchecked claims; each yes/no/unknown. The verdict is computed in code (any no → fail, all yes → pass, else unknown). Runs with no answer (halted, budget_exhausted, llm_error, no hypothesis) fail in code without a call.
- Verdicts live in `evals/judgments/<fault>/<record>-run<i>.json` (committed), keyed by a hash of prompt version + model + everything shown. Bump `PROMPT_VERSION` when the judge prompt changes, or old verdicts are reused. `evals/run.py` reads them; it never calls an API.
- The verdict tool schema is inlined (no `$ref`): with `$defs` Gemini dropped the nested `retrieved` fields.
- Labels: `evals/calibration/labels.jsonl`, written only by the user through `evals.label`, which hides the judge's verdict. Grading standard is strict (user decision 2026-12-27): pass only if every root cause is found (one of two causes, or the surface symptom, is a fail), cited, and every required evidence item retrieved; the judge prompt already applies it. First round: blind kappa 0.27 (all 22 disagreements human pass / judge fail, on hard faults). After review (2026-12-27): 0.97, 21 labels changed, 1 disagreement left (dns-001 run3). `--disagreements` re-labels those; labels are append-only and Stage 5 always prints the blind kappa next to the reviewed one. Kappa (`evals/kappa.py`) and the position-bias check are in Stage 5 of `evals/run.py`.
- Budget: `PacedLLM` + `DailyQuota` (`agent/resilience.py`, counter in `.quota/`, git-ignored) on both the agent hook (key1, `AGENT_DAILY_CAP`, default 300) and the judge (key2, `--daily-cap`, default 200). A spent cap stops the harness after the current fault's cleanup.

## Worker (`worker/`)

- Claims jobs with one `UPDATE ... FROM (SELECT ... FOR UPDATE SKIP LOCKED)`: a row is claimable when queued and past `run_after`, or running with an expired `lease_until` (its worker died). Every claim increments `attempts`.
- Outcomes: any report (including `halted`, `budget_exhausted`, `spine_only`) → `done`; `llm_error` or an exception → `queued` again after `retry_base_s * 2^(attempt-1)`; the last attempt → `dead` (the dead-letter queue). Each attempt's result goes to `investigation_results` keyed (job_id, attempt).
- `finish` is fenced on (worker_id, attempt, status running): a worker whose lease expired cannot overwrite the new owner's result. `lease_s` (900) must stay above Stage 4's wall-time cap.
- `WORKER_SPINE_ONLY=true` runs the spine without a model, for running the pipeline before a model is chosen. Without it and without `AGENT_LLM_*` the worker refuses to start.
- Schema lives in `ingest/schema.sql` (ingest applies it at startup). Postgres tests for both packages use `INGEST_TEST_DATABASE_URL` and drop both tables.

- On kind (`deploy/agent/`, namespace `incident-agent`, `kubectl apply -k deploy`): one image `incident-agent:dev` (root `Dockerfile`) runs both ingest and the worker; Postgres is a one-replica StatefulSet. Secrets `agent-db` and `ingest-token` are generated in the cluster by `deploy-agent.sh` (also copied to `monitoring/ingest-token` for Alertmanager), never written to disk. Pods set `enableServiceLinks: false`: otherwise the Service `ingest` injects `INGEST_PORT=tcp://...`, which pydantic reads as ingest's own `port` setting and crashes.
- Alertmanager (`deploy/dev/monitoring-values.yaml`) sends every alert except Watchdog/InfoInhibitor to `ingest.incident-agent.svc:8080/alerts`. It only forwards *firing* alerts, so most default rules (`for: 15m`) reach the agent 15 minutes after the fault; the probe's PatientService* alerts fire within ~2 minutes. While the runtime is deployed, fault-harness runs also produce jobs.
- Inspect: `kubectl -n incident-agent exec postgres-0 -- psql -U agent -d incident_agent -c 'select id, alertname, status, attempts from investigation_jobs'`.

## Ingest server (`ingest/`)

- Postgres is both the job queue and the dedupe store: table `investigation_jobs` (`ingest/schema.sql`), applied at startup. The UNIQUE `dedupe_key` (fingerprint + startsAt) is what makes dedupe and idempotent enqueue hold across replicas. Workers claim rows with `FOR UPDATE SKIP LOCKED` (see Worker).
- Status codes are chosen for Alertmanager, which retries 5xx and not 4xx: 401/413/422 for bad requests, 503 + `Retry-After` for a full queue or a store outage.
- Filtering (resolved, `Watchdog`/`InfoInhibitor`, the agent's own namespace, the severity allowlist) applies only to `/alerts`. `/investigate` always creates a new job.
- Settings are `INGEST_*` env vars (`ingest/config.py`); list settings take comma-separated values.

## What this is

A read-only Kubernetes incident-investigation agent: it takes an alert and returns ranked root-cause hypotheses, each citing evidence it actually retrieved. **The deliverable is the measurement apparatus** (fault library, trajectory judge, CI gate, cost and latency tracing); the agent is a side effect. Build stages and the metric each must produce are in README §8. A stage with no number is not done.

## Architecture (big picture)

```
Prometheus rules → Alertmanager → webhook → ingest API → job queue → worker → run_investigation(alert)
                                                                                  ├─ fixed spine (hardcoded, no LLM)
                                                                                  ├─ bounded LLM loop over 5 read-only tools
                                                                                  └─ schema-validated report → Postgres
evals/run.py → the same run_investigation() against injected faults → judge → CI gate
```

- **Prometheus decides what is an alert; Alertmanager decides where it goes.** The agent is an Alertmanager webhook receiver. One POST can carry several grouped alerts, and the same alert is resent while it keeps firing, so ingest must dedupe by fingerprint.
- **Fixed spine first:** alert target → `describe_resource` → `list_events` → `get_pod_logs` → `prometheus_query`. The LLM only chooses where the investigation branches.
- **Tools:** `prometheus_query`, `get_pod_logs`, `describe_resource`, `list_events`, `list_recent_deploys`. Strict schemas (`extra="forbid"`, enums, patterns, hard caps such as `max_lines ≤ 500` and range ≤ 24h). Each result is truncated to a token budget.
- **Typed errors:** `TRANSIENT` (retried in code, with backoff), `PERMANENT` (shown to the model, never retried), `REQUIRES_HUMAN` (halt). Never retry `PERMANENT`.
- **Evidence IDs:** every tool result gets an ID (E1, E2…); hypotheses must cite existing IDs, and the code rejects unknown ones. This is what makes "never assert anything unchecked" enforceable.
- **Hard per-run caps:** tool calls, tokens/$, wall time. Hitting one yields a partial report marked `budget_exhausted`, not a crash.
- **Prompt injection:** pod logs are attacker-controlled. Tool output goes in as structured tool results labeled untrusted data, never concatenated into instruction text.
- **Runtime pattern** (queue, worker pool, dead-letter queue, circuit breaker on the LLM, idempotent writes) is borrowed from the SkiTrak project as a *design*. Do not copy its `ski-agent` Python code: that was written by teammates.
- **Evals and production share one code path:** the worker and `evals/run.py` both call the same `run_investigation()`.

## Decisions already made

- **Read-only, always.** No write actions against the cluster, no auto-remediation. Enforced by a `get`/`list`/`watch`-only ServiceAccount (`deploy/rbac.yaml`), with no access to Secrets.
- **Python** for the agent and the evals (pydantic for tool schemas).
- **Model:** the agent runs on **`gemini-3.5-flash-lite`** (decided 2026-12-26) through Gemini's OpenAI-compatible endpoint (`AGENT_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`), behind `LLMClient` (`agent/llm.py`). Keys are in `APIKey` at the repo root (git-ignored; line 1 for the agent, line 2 spare/judge; lines 3 and 4 added 2026-12-28, each from its own Google Cloud project, so separate quotas: 3 = agent, 4 = judge for the v2 run; pass `AGENT_KEY_LABEL=key3` so its daily counter is separate): pass them as `AGENT_LLM_API_KEY="$(sed -n 1p APIKey)"`, never print them. These keys get 404 "no longer available to new users" for all 2.5 models and quota errors for pro models although `/models` lists them: probe a model with a real call before choosing it. List price $0.30 / $2.50 per million input/output tokens (`AGENT_LLM_USD_PER_MTOK_IN/OUT`, third-party sources). Gemini 3+ requires each function call's `extra_content.google.thought_signature` echoed back; the client keeps it on `ToolCall.extra`, and puts Google's documented placeholder (`skip_thought_signature_validator`) on the spine's made-up calls. **The judge is the same model, `gemini-3.5-flash-lite`, on key 2** (user decision 2026-12-26, after being told the self-preference risk: the README's different-family rule is relaxed for lack of other keys). Kappa against the user's labels is what has to show it is trustworthy; if kappa < 0.6, a different judge model is the first fix. The laptop (8 GB M3) cannot run a local model next to the cluster.
- **The cluster under test is the "patient":** the EKS platform converted to run on a local `kind` cluster (`patient/`), free and used for CI. Everything runs locally; GPU faults are out of scope unless EKS is brought up later.
- **Faults** are separate, versioned files under `faults/manifests/`, applied on top of a clean baseline and removed afterwards, with ground truth in `faults/library.yaml`. Runtime faults (load, node kill, deploy regression, mocked LLM-API 429s) also need an inject script and a cleanup step. Include benign negatives and tier faults easy/medium/hard.
- **CI replays recorded alerts and tool responses** instead of waiting for live alerts.
- **Stage 8 (red team) is out of scope** (user decision, 2026-12-26): no injected-payload faults and no attack success rate. The structural defence stays (tool output only inside `untrusted_data`, read-only RBAC). Don't propose it again.
- **Gemini quota is rate-limited on both keys:** spend it on purpose. Key 1 = agent, key 2 = judge (separate quotas); cache every judge verdict; probe with tiny calls; never loop retries against a 429.
- **Metrics:** report `pass^3` (succeeded on all 3 runs), not `pass@3`. Judge–human Cohen's kappa must be ≥ 0.6 before any result is reported. The human labels must come from the user, never from Claude.
- **Never hand-edit a result number.** Every number in the README results table must come from `evals/run.py`. That includes `evals/baseline.json`: it is written only by `evals.run --update-baseline`, and updating it is a deliberate, reviewed change (a lower baseline would hide a regression).

## Related repos

- `~/CS/EKS_Project`: the EKS platform (Terraform, vLLM, DCGM, `kube-prometheus-stack` installed as Helm release `monitoring`). Custom `PrometheusRule`s need the label `release: monitoring` or they are silently ignored. The Alertmanager webhook receiver is added through Helm values on `helm_release "monitoring"` in `terraform/addons.tf`.
- `~/CS/Ski_Project`: SkiTrak. The user's own runtime patterns are in `ski-consumer` (dead-letter queue, worker pool) and `ski-server` (`util/CircuitBreaker.java`).

## Conventions

- YAML files use `.yaml`, never `.yml` (including `.github/workflows/evals.yaml`, which README §9 calls `evals.yml`). Helm templates: one resource kind per file.

## Working with this user

- **Bug log:** every bug hit while implementing (including ones fixed on the spot, and environment quirks such as the `INGEST_PORT` service-link collision) gets an entry in `BUGS.md`: symptom, cause, fix, lesson. Found-but-unfixed bugs go under its "Open" section.
- **Codebase walkthrough done** (2026-12-27: worker, agent, ingest, faults; evals skipped by the user), so improvements may start. Improvement candidates are in `BUGS.md` ("Not bugs, but findings"). The Stage 3 baseline recordings and verdicts stay as they are: an improvement is a new agent version measured against them, never a change to them.

- Answers short; the user is learning AWS and Kubernetes, so explain new concepts briefly.
- For "how do I…" questions, show the commands; don't run them.
- Never create, change, or delete AWS resources without asking first. The AWS CLI default profile is an admin user, and resources cost real money.
