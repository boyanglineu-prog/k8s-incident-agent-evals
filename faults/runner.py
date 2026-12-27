"""Inject a fault, capture the alert it produces, undo it, record what happened.

    baseline healthy? ─► clear events ─► snapshot ─► inject ─► wait for alert
         ─► (investigate: later stages) ─► cleanup ─► baseline healthy again

Everything an injection changes is written to a state file before it is
changed, so `python -m faults cleanup <id>` still works after a crash or
Ctrl-C.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent.spine import is_exporter_pod
from agent.tools.fields import duration_seconds
from faults.cluster import ClusterError, Kubectl, parse_time, strip_for_restore
from faults.spec import FAULTS_DIR, Fault, ObjectRef
from ingest.alerts import label_fingerprint

FAULT_LABEL = "faults.agent-eval/id"
STATE_DIR = FAULTS_DIR / ".state"
RECORDED_DIR = FAULTS_DIR / "recorded"

# The healthy baseline: what must hold before injecting and after cleanup.
WATCHED_NAMESPACES = ["inference", "probe", "scaler-controller-system"]
PROBE_TARGETS = ["sentiment-api", "model-server"]
BASELINE_TIMEOUT_S = 600
LOAD_SCRIPT_CONFIGMAP = "load-script"


def log(msg: str) -> None:
    print(f"{datetime.now().strftime('%H:%M:%S')} {msg}", flush=True)


# ---------------- baseline ----------------

# Fire by design (Watchdog always; InfoInhibitor whenever another alert does).
IGNORED_ALERTS = {"Watchdog", "InfoInhibitor"}


def baseline_problems(k: Kubectl) -> list[str]:
    """Why the patient isn't at its healthy baseline; empty when it is."""
    try:
        return _baseline_problems(k)
    except ClusterError as e:
        # A slow or restarting Prometheus/API server means "not healthy yet",
        # not "stop the run".
        return [f"cluster API unavailable: {str(e)[-160:]}"]


def _baseline_problems(k: Kubectl) -> list[str]:
    problems = []
    for ns in WATCHED_NAMESPACES:
        for d in k.get_json("deployments", namespace=ns)["items"]:
            want = d["spec"].get("replicas", 1)
            have = d.get("status", {}).get("availableReplicas", 0)
            updated = d.get("status", {}).get("updatedReplicas", 0)
            if want == 0 or have < want or updated < want:
                problems.append(f"deployment {ns}/{d['metadata']['name']}: {have}/{want} available, {updated} updated")
    for t in PROBE_TARGETS:
        r = k.query(f'time() - probe_last_success_timestamp_seconds{{target="{t}"}}')
        if not r or float(r[0]["value"][1]) > 45:
            problems.append(f"probe: no successful request to {t} in the last 45s")
    # Rules that look back over a window (KubePodCrashLooping: 5m) stay active
    # after the pod they name is gone. Those are history, not ill health. A
    # kube-state-metrics alert about a Deployment/HPA/Job names the exporter's
    # own pod, which is never in the alert's namespace: that one is live.
    live_pods = {(p["metadata"]["namespace"], p["metadata"]["name"])
                 for ns in WATCHED_NAMESPACES for p in k.get_json("pods", namespace=ns)["items"]}
    for a in k.alerts():
        labels = a["labels"]
        if labels["alertname"] in IGNORED_ALERTS:
            continue
        if not (labels.get("namespace") in WATCHED_NAMESPACES or labels["alertname"].startswith("Patient")):
            continue
        if ("pod" in labels and not is_exporter_pod(labels)
                and (labels.get("namespace"), labels["pod"]) not in live_pods):
            continue
        problems.append(f"alert {labels['alertname']} {a['state']} ({_short_labels(labels)})")
    return problems


def wait_for_baseline(k: Kubectl, timeout_s: float = BASELINE_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout_s
    last: list[str] = []
    while True:
        problems = baseline_problems(k)
        if not problems:
            return
        if problems != last:
            log("waiting for healthy baseline: " + "; ".join(problems))
            last = problems
        if time.monotonic() > deadline:
            raise ClusterError("baseline not healthy: " + "; ".join(problems))
        time.sleep(10)


# ---------------- state (what to undo) ----------------

@dataclass
class State:
    fault_id: str
    started_at: str
    snapshots: list[dict[str, Any]] = field(default_factory=list)  # objects as before
    created: list[dict[str, str]] = field(default_factory=list)  # {resource, namespace, name}
    undo: list[list[str]] = field(default_factory=list)  # kubectl argument lists
    namespaces: list[str] = field(default_factory=list)  # whose events to clear

    @property
    def path(self) -> Path:
        return STATE_DIR / f"{self.fault_id}.json"

    def save(self) -> None:
        STATE_DIR.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(self.__dict__, indent=2))

    @classmethod
    def load(cls, fault_id: str) -> State | None:
        p = STATE_DIR / f"{fault_id}.json"
        return cls(**json.loads(p.read_text())) if p.exists() else None


# ---------------- inject ----------------

def inject(k: Kubectl, fault: Fault) -> State:
    manifest = fault.manifest()
    if State.load(fault.id):
        raise ClusterError(f"{fault.id} is already injected: run `python -m faults cleanup {fault.id}` first")
    state = State(fault.id, datetime.now(UTC).isoformat())
    state.save()

    def touch_ns(ns: str | None) -> None:
        if ns and ns not in state.namespaces:
            state.namespaces.append(ns)

    def snapshot(ref: ObjectRef) -> None:
        key = (ref.resource, ref.namespace, ref.name)
        if any((s["resource"], s["namespace"], s["name"]) == key for s in state.snapshots):
            return
        obj = k.get_json(ref.resource, ref.name, ref.namespace)
        state.snapshots.append({"resource": ref.resource, "namespace": ref.namespace, "name": ref.name,
                                "kind": ref.kind, "object": strip_for_restore(obj)})
        touch_ns(ref.namespace)
        state.save()

    # Start from a clean slate: events from earlier runs would mislead.
    for ns in WATCHED_NAMESPACES:
        k.run("delete", "events", "--all", "-n", ns)

    for p in manifest.patches:
        snapshot(p.target)
    for ref in manifest.snapshot:
        snapshot(ref)
    for p in manifest.patches:
        log(f"patch {p.target}")
        args = ["patch", p.target.resource, p.target.name, "--type", p.type, "-p", json.dumps(p.patch)]
        if p.target.namespace:
            args += ["-n", p.target.namespace]
        k.run(*args)

    for obj in manifest.create:
        obj = json.loads(json.dumps(obj))
        obj["metadata"].setdefault("labels", {})[FAULT_LABEL] = fault.id
        ns = obj["metadata"].get("namespace")
        state.created.append({"resource": obj["kind"].lower(), "namespace": ns, "name": obj["metadata"]["name"]})
        touch_ns(ns)
        state.save()
        log(f"create {obj['kind']} {ns + '/' if ns else ''}{obj['metadata']['name']}")
        k.apply_json(obj, "create")

    for action in manifest.actions:
        _run_action(k, fault, action, state, snapshot, touch_ns)
    state.save()
    return state


def _run_action(k: Kubectl, fault: Fault, a: Any, state: State,
                snapshot: Callable[[ObjectRef], None], touch_ns: Callable[[str | None], None]) -> None:
    if a.type == "rollout_restart":
        snapshot(a.target)
        log(f"rollout restart {a.target}")
        k.run("rollout", "restart", f"{a.target.resource}/{a.target.name}", "-n", a.target.namespace)
    elif a.type == "scale":
        snapshot(a.target)
        log(f"scale {a.target} to {a.replicas}")
        k.run("scale", f"{a.target.resource}/{a.target.name}", f"--replicas={a.replicas}", "-n", a.target.namespace)
    elif a.type == "delete_pods":
        touch_ns(a.namespace)
        log(f"delete pods {a.namespace} -l {a.selector}")
        k.run("delete", "pods", "-n", a.namespace, "-l", a.selector, "--wait=false")
    elif a.type == "taint":
        state.undo.append(["taint", "node", a.node, a.taint + "-"])
        state.save()
        log(f"taint node {a.node} {a.taint}")
        k.run("taint", "node", a.node, a.taint, "--overwrite")
    elif a.type == "cordon":
        state.undo.append(["uncordon", a.node])
        state.save()
        log(f"cordon node {a.node}")
        k.run("cordon", a.node)
    elif a.type == "load":
        name = f"load-{fault.id}"
        state.created.append({"resource": "job", "namespace": "probe", "name": name})
        state.save()
        log(f"load on {a.service}: {a.concurrency} concurrent for {a.duration}")
        k.apply_json(_load_job(name, fault.id, a), "create")
    elif a.type == "sleep":
        log(f"sleep {a.duration}")
        time.sleep(duration_seconds(a.duration))


def _load_job(name: str, fault_id: str, a: Any) -> dict[str, Any]:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": "probe", "labels": {FAULT_LABEL: fault_id}},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": duration_seconds(a.duration) + 60,
            "template": {
                "metadata": {"labels": {FAULT_LABEL: fault_id, "app": "patient-load"}},
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [{
                        "name": "load",
                        "image": "python:3.12-alpine",
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["python", "-u", "/app/load.py"],
                        "env": [
                            {"name": "TARGET", "value": a.service},
                            {"name": "CONCURRENCY", "value": str(a.concurrency)},
                            {"name": "DURATION_S", "value": str(duration_seconds(a.duration))},
                        ],
                        "resources": {"requests": {"cpu": "50m", "memory": "32Mi"},
                                      "limits": {"cpu": "500m", "memory": "128Mi"}},
                        "volumeMounts": [{"name": "script", "mountPath": "/app"}],
                    }],
                    "volumes": [{"name": "script", "configMap": {"name": LOAD_SCRIPT_CONFIGMAP}}],
                },
            },
        },
    }


# ---------------- alert capture ----------------

def capture_alert(k: Kubectl, fault: Fault, since: datetime, *, poll_s: float = 10) -> dict[str, Any] | None:
    """Wait for the fault's alert; return it shaped like an Alertmanager webhook alert."""
    spec = fault.alert
    min_active = timedelta(seconds=duration_seconds(spec.min_active))
    deadline = time.monotonic() + duration_seconds(spec.timeout)
    seen_state = None
    while time.monotonic() < deadline:
        try:
            alerts = k.alerts()
        except ClusterError as e:
            log(f"alerts unavailable, retrying: {str(e)[-120:]}")
            time.sleep(poll_s)
            continue
        for a in alerts:
            labels = a["labels"]
            if labels.get("alertname") != spec.name:
                continue
            if any(labels.get(key) != value for key, value in spec.match.items()):
                continue
            active_at = parse_time(a["activeAt"])
            if active_at < since - timedelta(seconds=30):
                continue  # left over from before the injection
            if a["state"] != seen_state:
                log(f"alert {spec.name} {a['state']} since {active_at.astimezone():%H:%M:%S}")
                seen_state = a["state"]
            if datetime.now(UTC) - active_at >= min_active:
                return {
                    "status": "firing",
                    "labels": labels,
                    "annotations": a.get("annotations", {}),
                    "startsAt": active_at.isoformat().replace("+00:00", "Z"),
                    "endsAt": "0001-01-01T00:00:00Z",
                    "generatorURL": "",
                    "fingerprint": label_fingerprint(labels),
                }
        time.sleep(poll_s)
    return None


# ---------------- cleanup ----------------

def cleanup(k: Kubectl, fault_id: str) -> bool:
    state = State.load(fault_id)
    if state is None:
        log(f"{fault_id}: nothing to clean up")
        return False
    started = datetime.fromisoformat(state.started_at)

    for c in reversed(state.created):
        log(f"delete {c['resource']} {c['namespace'] or ''}/{c['name']}")
        args = ["delete", c["resource"], c["name"], "--ignore-not-found", "--wait=true"]
        if c["namespace"]:
            args += ["-n", c["namespace"]]
        k.run(*args)
    for undo in reversed(state.undo):
        log(f"undo: kubectl {' '.join(undo)}")
        k.run(*undo, check=False)
    for s in state.snapshots:
        log(f"restore {s['kind']} {s['namespace'] or ''}/{s['name']}")
        k.apply_json(s["object"], "replace")

    for s in state.snapshots:
        if s["kind"] == "Deployment":
            _wait_rolled_out(k, s["namespace"], s["name"])
            _delete_fault_replicasets(k, s["namespace"], s["name"], started)

    for ns in sorted(set(state.namespaces)):
        _nudge_replicasets(k, ns)

    # Pods of the fault are gone; their events would mislead the next run.
    for ns in sorted(set(state.namespaces) | set(WATCHED_NAMESPACES)):
        k.run("delete", "events", "--all", "-n", ns)
    state.path.unlink()
    return True


def _nudge_replicasets(k: Kubectl, namespace: str) -> None:
    """Make every ReplicaSet short of pods retry now.

    After refused pod creations (quota, admission) the ReplicaSet controller
    backs off for up to ~10 minutes, and removing the cause doesn't wake it.
    Any update to the ReplicaSet does: add an annotation and remove it again.
    """
    for rs in k.get_json("replicasets", namespace=namespace)["items"]:
        want, have = rs["spec"].get("replicas", 0), rs.get("status", {}).get("replicas", 0)
        if want > have:
            name = rs["metadata"]["name"]
            log(f"nudge replicaset {namespace}/{name} ({have}/{want} pods)")
            k.run("annotate", "replicaset", name, "-n", namespace, f"{FAULT_LABEL}-nudge={time.time():.0f}", "--overwrite")
            k.run("annotate", "replicaset", name, "-n", namespace, f"{FAULT_LABEL}-nudge-")


def _wait_rolled_out(k: Kubectl, namespace: str, name: str, timeout_s: float = 300) -> None:
    """Wait until the restored Deployment has fully rolled out.

    Not `kubectl rollout status`: it fails at once while the Deployment still
    carries the fault's ProgressDeadlineExceeded condition, which only clears
    once the new rollout makes progress.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        d = k.get_json("deployment", name, namespace)
        st, want = d.get("status", {}), d["spec"].get("replicas", 1)
        if (st.get("observedGeneration", 0) >= d["metadata"]["generation"]
                and st.get("updatedReplicas", 0) == want
                and st.get("availableReplicas", 0) == want
                and st.get("replicas", 0) == want):
            return
        if time.monotonic() > deadline:
            raise ClusterError(f"deployment {namespace}/{name} did not roll out within {timeout_s:.0f}s: {st}")
        time.sleep(5)


def _delete_fault_replicasets(k: Kubectl, namespace: str, deployment: str, since: datetime,
                              timeout_s: float = 120) -> None:
    """Drop the revisions the fault created, so the next fault's deploy history is clean.

    Restoring the template makes the Deployment reuse its pre-fault ReplicaSet,
    so every ReplicaSet created since the injection belongs to the fault. The
    controller scales them to 0 a moment after the rollout completes: wait for
    that, then delete them.
    """
    uid = k.get_json("deployment", deployment, namespace)["metadata"]["uid"]
    # creationTimestamp has whole seconds; `since` has microseconds. Without
    # the slack, a ReplicaSet created in the injection's own second is missed.
    since = since - timedelta(seconds=2)
    deadline = time.monotonic() + timeout_s
    while True:
        fault_rs = [
            rs for rs in k.get_json("replicasets", namespace=namespace)["items"]
            if any(o.get("uid") == uid for o in rs["metadata"].get("ownerReferences", []))
            and parse_time(rs["metadata"]["creationTimestamp"]) >= since
        ]
        busy = [rs["metadata"]["name"] for rs in fault_rs
                if rs["spec"].get("replicas", 0) or rs.get("status", {}).get("replicas", 0)]
        if not busy:
            break
        if time.monotonic() > deadline:
            raise ClusterError(f"fault replicasets still have pods: {busy}")
        time.sleep(3)
    for rs in fault_rs:
        log(f"delete fault revision replicaset {namespace}/{rs['metadata']['name']}")
        k.run("delete", "replicaset", rs["metadata"]["name"], "-n", namespace)


# ---------------- one full run ----------------

Investigate = Callable[[Fault, dict[str, Any]], dict[str, Any]]


def run_fault(k: Kubectl, fault: Fault, investigate: Investigate | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {"fault_id": fault.id, "started_at": datetime.now(UTC).isoformat()}
    log(f"=== {fault.id} ({fault.fault_class}, {fault.difficulty}) ===")
    wait_for_baseline(k)
    try:
        injected = datetime.now(UTC)
        inject(k, fault)
        record["injected_at"] = injected.isoformat()
        alert = capture_alert(k, fault, injected)
        record["alert"] = alert
        if alert is None:
            log(f"no {fault.alert.name} alert within {fault.alert.timeout}")
        else:
            record["seconds_to_alert"] = round((datetime.now(UTC) - injected).total_seconds())
            if investigate is not None:
                record["investigation"] = investigate(fault, alert)
                # Saved now, not only at the end: the agent's runs cost API quota and the
                # wait for the baseline can take minutes. A harness killed during cleanup
                # or that wait keeps them (the record then lacks baseline_restored, so
                # Stage 2 shows the fault unverified until a complete run).
                _save_record(record)
    finally:
        cleanup(k, fault.id)
    try:
        wait_for_baseline(k)
        record["baseline_restored"] = True
    except ClusterError as e:
        log(str(e))
        record["baseline_restored"] = False
    record["finished_at"] = datetime.now(UTC).isoformat()
    _save_record(record)
    return record


def _save_record(record: dict[str, Any]) -> Path:
    folder = RECORDED_DIR / record["fault_id"]
    folder.mkdir(parents=True, exist_ok=True)
    stamp = record["started_at"][:19].replace(":", "").replace("-", "")
    path = folder / f"{stamp}.json"
    path.write_text(json.dumps(record, indent=2) + "\n")
    return path


def _short_labels(labels: dict[str, str]) -> str:
    keep = ("namespace", "pod", "deployment", "service", "container", "node")
    return ", ".join(f"{k}={labels[k]}" for k in keep if k in labels)
