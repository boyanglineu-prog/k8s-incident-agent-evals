# Bug log

Every bug hit while building this project: symptom, cause, fix, and the lesson worth keeping.
Newest section last. Add an entry whenever a bug is found (see CLAUDE.md), including ones fixed on the spot.

## Patient (the kind cluster under test)

- **scaler-controller crash-looped** ("failed to list ScalingPolicy ... forbidden").
  - Cause: converting from EKS, its RBAC moved to namespace `inference`, but its cache was still hardcoded to `default`.
  - Fix: `--watch-namespace` flag (default `inference`), which must match its Role in `rbac-inference.yaml`.
  - Lesson: when an app's permissions move namespace, check where the app itself looks.
- **Helm refused to manage objects first created with kubectl.**
  - Fix: adopted them by adding Helm's label `app.kubernetes.io/managed-by=Helm` and the `meta.helm.sh/release-*` annotations, then `helm upgrade --install`.
- **Helm upgrade conflicts** with fields last written by kubectl (fault cleanup uses `kubectl replace`).
  - Fix: `helm upgrade --force-conflicts`. The charts are the source of truth.
- **Restart spiral under load**: liveness probes with a 1s timeout killed busy pods, the replacements were slow, and Prometheus was starved and a 503 crashed the harness.
  - Fix: at most 2 replicas per service, liveness timeout 5s and failureThreshold 6, harness tolerates API errors.
  - Lesson: on an 8 GB laptop, aggressive probes plus load cause a feedback loop.
- **Noisy baseline latency** (p90 1-2.5s with no fault).
  - Cause: thread oversubscription: llama.cpp and torch each started 8 threads inside small CPU limits, so both were throttled.
  - Fix: `OMP_NUM_THREADS=1` for sentiment-api, llama.cpp `--threads 2`. p90 dropped to ~0.5s.
- **`kind load` failed** for the multi-platform python image. The node pulls that image itself instead.

## Fault library and harness (`faults/`)

- **Harness crashed on the first run**: `kubectl rollout status` fails on a Deployment that still carries ProgressDeadlineExceeded.
  - Fix: own wait loop (`_wait_rolled_out`).
- **Fault ReplicaSets were left behind** after cleanup (the next fault's `list_recent_deploys` would show them).
  - Causes: a race (the controller scales the old ReplicaSet to 0 after the rollout), and `creationTimestamp` has second precision while `since` had microseconds.
  - Fix: wait for scale to 0, 2s slack, regression test.
- **`quota-001`**: `KubeDeploymentReplicasMismatch` never fired; it is suppressed while `replicas_updated` changes. The fault now uses `PatientServiceFailing`. After the quota was removed, the ReplicaSet controller waited ~10.5 min to retry, so cleanup nudges ReplicaSets (annotate, then remove the annotation).
- **`scaler-max-001` was invalid**: a control run (same load, no fault) showed the uncapped patient was just as slow and also alerted. The cause did not cause the symptom. Fault removed.
  - Lesson: every load-based fault needs a control run.
- **`hpa-maxed-001` at 6 clients overloaded the node**: Prometheus was killed by its liveness probe and the operator crash-looped. Controls at 4 clients separate capped (alerts) from uncapped (silent), so it runs 4.
- **First benign-burst control failed** at 6 clients (PatientServiceSlow fired). 2 clients keep p90 at 0.2-0.4s.
- **Flaky faults that raced model-server's startup**: model-server is ready in under 1s from page cache, otherwise ~30s. `liveness-aggressive-001` moved to sentiment-api.
- **`benign-pod-deleted-001` never alerted, by design**: short pod replacements are suppressed. Replaced by `benign-traffic-burst-001`.
- **Spine and baseline check targeted the kube-state-metrics exporter pod** (404).
  - Cause: kube-state-metrics alerts carry the exporter's own `pod` label next to the real object's label.
  - Fix: `is_exporter_pod()` in `agent/spine.py`, also used by the harness's baseline check (which had silently skipped those alerts).
- **Control script crashed** on a Prometheus "no endpoints" error. It now retries on `ClusterError`.
- **zsh does not word-split `$VAR`**: a fault-id list became one huge id. Pass lists with `xargs`.

- **Agent runs lost when the harness was killed** (2026-12-27, v1 measurement: the OS killed it for low memory while it waited for the baseline after deploy-cpu-limit-001's cleanup).
  - Cause: `run_fault` wrote the record only at the very end, after cleanup and the baseline wait; the 3 paid agent runs were never saved.
  - Fix: save the record right after the investigation too (same path, overwritten at the end).
  - Lesson: persist expensive results as soon as they exist. Also: on the 8 GB laptop the kind VM takes ~8 GB; close Chrome during long runs.

## Runtime (ingest, worker, deploy)

- **ingest crash-looped on kind**: Kubernetes injects `INGEST_PORT=tcp://10.96.x.x:8080` into every pod in the namespace because a Service is named `ingest` (service links, a Docker-links-era convention). Pydantic read that as ingest's own `INGEST_PORT` setting and failed to parse it.
  - Fix: `enableServiceLinks: false` on every pod.
  - Lesson: an env prefix that equals a Service name collides with Kubernetes' injected variables.
- **Postgres tests errored** on the first run while the container was still starting. A rerun passed; wait for readiness first.
- **store.py connection wrapper** was convoluted; replaced with a `@contextmanager`.

## Agent and model (`agent/`)

- **Gemini 404 "no longer available to new users"** for every 2.5 model on these keys, and quota errors for pro models, although `/models` lists them. Probe a model with a real call before choosing it.
- **Gemini 400 "missing thought_signature"**: Gemini 3+ requires each function call's signature echoed back.
  - Fix: keep it on `ToolCall.extra`; the spine's made-up calls get Google's placeholder `skip_thought_signature_validator`.
- **Gemini 503s during the baseline run** (8 times). Handled by the harness rerun on TRANSIENT `llm_error`; all recovered.

- **The fingerprint flagged a record-only change** (2026-12-28): recording a rejected call's arguments in `CallOutcome` (`agent/tools/base.py`) changed v2's fingerprint, because all tool code is hashed. Nothing the model sees had changed. Fix: capture the arguments in `agent/loop.py` instead (not hashed); fingerprint unchanged. Lesson: the fingerprint is deliberately coarse; put bookkeeping outside the hashed files rather than weakening the hash.

## Evals (`evals/`)

- **Replay mismatch on 7 faults**: `ReplayTool` used the default 2000-token budget instead of the real tools' budgets (logs 3000). Fix: copy `max_output_tokens` and `keep` from the real tool class.
- **A loop variable `m` shadowed the metrics dict** in Stage 4. Renamed.
- **Judge dropped the nested `retrieved` field** when the verdict schema used `$defs`. Fix: inline the schema (no `$ref`).
- **Judge still occasionally omits a required field** (2 of 105 calls), and key 2 hit one 429. Stored as an error verdict; `needs_call` re-queues it on the next run. Working as designed.
- **Labeling tool showed runs in library order**: the first 20-30 labels would have covered ~8 mostly easy faults and skewed kappa. Fix: stable shuffled order (hash of the case id).
- **Test asserting `evals.run.main() == 0`** depended on live records; it now tests `stage1()` directly.
- **Judge test fixture** had a summary below the 10-character minimum.

- **v1's `list_resources` summary hid the key signal** (hpa-maxed-001: v0 2/3 → v1 0/3).
  - Cause: the HPA line showed `current 1 desired 1`; Kubernetes clamps desiredReplicas to maxReplicas, so a capped HPA looks healthy. The `ScalingLimited=True(TooManyReplicas)` condition and the 398% CPU were dropped. The model read the one-liner, concluded the HPA was fine, and never described it.
  - Fix (v1.1): every summary line appends abnormal status conditions (`PROBLEM ...`); HPA shows current/target utilization; Pod shows last exit reason; Node shows taint names.
  - Lesson: a cheap overview that looks complete discourages the deeper look. Summaries must keep the failure signals.
- **The version fingerprint missed tool code**: it hashed tool names, descriptions and schemas, not what the tools return, so v1.1's output change passed the pin test unnoticed. Fix: the fingerprint covers `agent/tools/*.py` from v1.1.
- **Stage 4 gated numbers move when new fault runs are recorded** (2026-12-28): after the v1.1 run, the gate flagged `stage4.robust.evidence_recovered` 0.979 -> 0.958 and `runs_fully_recovered` 27 -> 25 with no code change. Stage 4 replays each fault's *latest* recording, so new recordings change the sample (and which calls the seeded injector fails). Fix (2026-12-28): Stage 4 replays the record pinned per spine fingerprint in `evals/stage4_recordings.json` (`python -m evals.replay --pin`); unpinned, Stage 4 fails. Lesson: a gated number must be a function of the code, not of whichever data happened to be recorded last.

## Open (found, not fixed)

- **Benign false positives vs judge disagree**: on both benign faults the agent reports `root_cause_found` (counted as a false positive, 6/6), yet the judge passes those runs because the mechanism is right ("replicas 0"). One of the two definitions needs to change.
- **`evals.label` prompt has no line editing**: arrow keys typed into the note show up as `^[[D` (one note is garbled). `import readline` would fix it.
- **Unused `failed` status** in `ingest/schema.sql`.
- **Prometheus operator liveness timeout** is tight under node load.
- **`hpa-maxed-001` alerts only some of the time** (2026-12-28): in the overnight v1.1 run it raised no `PatientServiceSlow` within 12m, twice in a row (00:06 and 01:26), though it alerted in the baseline run and in the v1/v1.1 checks the day before. Right after cleanup (a second pod starting) the alert did go pending, so latency under 4 clients sits near the threshold. Cause not confirmed; candidates: the 4-client load is marginal, or patient state at night differs (page cache, other pods). Lesson: a load-based fault near its alert threshold is flaky, like the startup-time faults. Fix options, each needing a new control run (`faults/control.py`): more clients (6 overloaded the node), a longer load, or a lower CPU limit for the fault. The v1.1 measurement uses the 3 hpa-maxed runs from 2026-12-27 22:28 (same fingerprint).
- **v2 tool-call validity fell to 88.7%** (220/248; v0 95.4%, v1 93.4%) (2026-12-28): 28 invalid calls, 27 of them `list_resources`: 16 kind not in the enum, 7 namespace not on the allowlist, 4 scope (namespace given for Node, missing for PVC). Likely cause: the v2 checklist names kinds the tool lacks (endpoints, ConfigMap, CoreDNS in kube-system), so the model asks for them. Not confirmed: a rejected call's arguments were not recorded, so the exact kinds asked for were lost. They are recorded from 2026-12-28 (`model_calls[].args`); next: read them from the next v2 run, then add the kinds or reword the prompt (a v2.1). First data (held-out run, 2026-12-28): on limitrange-001, v2 asked `list_resources` for LimitRange 7 times across 3 runs (not a supported kind, asked again after the rejection), for ValidatingWebhookConfiguration once, and sent `namespace: null` for ResourceQuota twice. Adding LimitRange because of this would tune on a held-out fault: if done, mark limitrange-001 as no longer held out.
- **Judge false pass on a held-out fault** (2026-12-28): `pullpolicy-always-001` record 20261229T011729 run 1 blames the image ("sentiment-api:dev does not exist") and never mentions imagePullPolicy, yet the judge passed it, its reason claiming the report references "the deployment change (imagePullPolicy change)" (the deploy diff in the evidence shows it; the report doesn't). Runs 2 (summary names the policy change) and 3 (fail) are right. Verdict left as is (labels come from the user only). Lesson: kappa 0.97 was measured on the tuning faults; on new fault types the judge can credit the report with what the evidence shows. A small blind label round on held-out runs would measure it.

## Not bugs, but findings (agent quality, for the improvement round)

- **Tool gap**: no tool lists objects of a kind, so the agent guesses names (`node-1`, `minikube`) and never finds NetworkPolicies it cannot name (netpol-ingress, 0/3). Also no Role/RoleBinding kind at all, although RBAC allows reading them: rbac-controller's required evidence was unreachable. **Addressed in agent v1** (`list_resources`; Role, RoleBinding, ResourceQuota in `describe_resource`); measurement pending.
- **Reasoning gap**: targetport-001 retrieved both `targetPort: 8080` (E1) and `containerPort: 8000` but never compared them.
- **Stops at the first or surface cause**: multi-cause faults (one of two causes), scaler-min-zero ("replicas 0" instead of the ScalingPolicy).
- **v1.1 check on hpa-maxed-001 (2026-12-27): 1/3** (v0 2/3, v1 0/3). The fixed HPA summary works: the one run that listed the HPA saw `PROBLEM ScalingLimited=True(TooManyReplicas)`, `cpu 400%/70%` and passed. The two failing runs never looked at the HPA (alert `PatientServiceSlow` targets the Service, so the spine fetches no HPA evidence; the model blamed CPU). Investigation behaviour, for v2: spine fetches the HPA scaling a Service/Deployment target, and/or prompt "slow or saturated service → can it scale?". 3 runs is too few to rank versions on one fault.
- **Judge-human kappa 0.27** on the first blind round: a standard mismatch (all 22 disagreements human pass / judge fail), not a judge bug. Strict standard chosen; after the user's review kappa 0.97 (21 labels changed; blind 0.27 stays on record). Confirm with a fresh blind round on new runs.
