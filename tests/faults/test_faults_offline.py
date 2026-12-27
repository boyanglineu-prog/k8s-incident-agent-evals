"""The fault library and harness logic, without a cluster."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from agent.config import AgentSettings
from faults.cluster import ClusterError, Kubectl, parse_time, strip_for_restore
from faults.runner import capture_alert
from faults.spec import Fault, Manifest, load_library


def test_library_and_every_manifest_are_valid():
    lib = load_library()
    assert lib.faults
    for f in lib.faults:
        f.manifest()


def test_every_alert_points_the_agent_at_the_patient():
    # the alert is the investigation's input: it must name a namespace the agent may read
    allowed = set(AgentSettings().namespaces)
    for f in load_library().faults:
        assert f.alert.match.get("namespace") in allowed or f.alert.name.startswith("Patient"), f.id


def test_manifest_rejects_unknown_actions_and_empty():
    with pytest.raises(ValidationError):
        Manifest.model_validate({"actions": [{"type": "kubectl_exec", "cmd": "rm -rf /"}]})
    with pytest.raises(ValidationError):
        Manifest.model_validate({})


def test_fault_id_and_manifest_path_must_agree():
    base = {"difficulty": "easy", "description": "d", "alert": {"name": "A"},
            "ground_truth": {"root_cause": "r", "signals": ["s"], "required_evidence": ["e"]}}
    Fault.model_validate({"id": "x-001", "class": "config", "inject": "manifests/x-001.yaml", **base})
    with pytest.raises(ValidationError):
        Fault.model_validate({"id": "x-001", "class": "config", "inject": "manifests/y-001.yaml", **base})
    with pytest.raises(ValidationError):
        Fault.model_validate({"id": "x-001", "class": "typo", "inject": "manifests/x-001.yaml", **base})


def test_harness_refuses_other_contexts():
    with pytest.raises(ClusterError):
        Kubectl("arn:aws:eks:us-west-2:123:cluster/prod")


def test_parse_time_handles_nanoseconds():
    assert parse_time("2026-12-25T20:01:20.123456789Z") == datetime(2026, 12, 25, 20, 1, 20, 123456, tzinfo=UTC)
    assert parse_time("2026-12-25T20:01:20Z") == datetime(2026, 12, 25, 20, 1, 20, tzinfo=UTC)


def test_strip_for_restore():
    obj = {"kind": "Deployment", "metadata": {"name": "d", "resourceVersion": "1", "uid": "u",
           "managedFields": [], "labels": {"a": "b"}}, "spec": {"x": 1}, "status": {"y": 2}}
    out = strip_for_restore(obj)
    assert out == {"kind": "Deployment", "metadata": {"name": "d", "labels": {"a": "b"}}, "spec": {"x": 1}}
    assert "status" in obj  # original untouched


class FakeK:
    def __init__(self, alerts):
        self._alerts = alerts

    def alerts(self):
        return self._alerts


def _fault(**alert):
    lib = load_library()
    return lib.faults[0].model_copy(update={"alert": lib.faults[0].alert.model_copy(update=alert)})


def _ts(seconds_ago):
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


def test_capture_matches_labels_and_waits_for_min_active():
    fault = _fault(name="KubePodCrashLooping", match={"namespace": "inference"}, min_active="30s", timeout="1s")
    since = datetime.now(UTC) - timedelta(minutes=5)
    young = {"labels": {"alertname": "KubePodCrashLooping", "namespace": "inference"}, "state": "pending", "activeAt": _ts(5)}
    other = {"labels": {"alertname": "KubePodCrashLooping", "namespace": "kube-system"}, "state": "firing", "activeAt": _ts(120)}
    assert capture_alert(FakeK([young, other]), fault, since, poll_s=0) is None
    ready = {**young, "activeAt": _ts(40), "annotations": {"summary": "s"}}
    alert = capture_alert(FakeK([ready]), fault, since, poll_s=0)
    assert alert["status"] == "firing" and alert["labels"]["namespace"] == "inference"
    assert alert["annotations"] == {"summary": "s"} and len(alert["fingerprint"]) == 16


def test_capture_ignores_alerts_older_than_the_injection():
    fault = _fault(name="X", match={}, min_active="1s", timeout="1s")
    stale = {"labels": {"alertname": "X"}, "state": "firing", "activeAt": _ts(3600)}
    assert capture_alert(FakeK([stale]), fault, datetime.now(UTC) - timedelta(seconds=60), poll_s=0) is None


class FakeRS:
    """Just enough of Kubectl for _delete_fault_replicasets."""

    def __init__(self, replicasets):
        self.rs, self.deleted = replicasets, []

    def get_json(self, resource, name=None, namespace=None, selector=None):
        if resource == "deployment":
            return {"metadata": {"uid": "d1"}}
        return {"items": self.rs}

    def run(self, *args, **kw):
        self.deleted.append(args[2])


def _rs(name, created, replicas=0):
    return {"metadata": {"name": name, "creationTimestamp": created, "ownerReferences": [{"uid": "d1"}]},
            "spec": {"replicas": replicas}, "status": {"replicas": replicas}}


def test_fault_replicaset_created_in_the_injection_second_is_deleted():
    from faults.runner import _delete_fault_replicasets

    since = datetime(2026, 12, 26, 15, 29, 6, 500000, tzinfo=UTC)  # injection at .5s
    k = FakeRS([
        _rs("pre-fault", "2026-12-25T20:01:20Z", replicas=1),
        _rs("fault", "2026-12-26T15:29:06Z"),  # same second, truncated
    ])
    _delete_fault_replicasets(k, "inference", "model-server", since)
    assert k.deleted == ["fault"]


class Flaky:
    def __init__(self, fail_times, alerts):
        self.fail_times, self._alerts = fail_times, alerts

    def alerts(self):
        if self.fail_times:
            self.fail_times -= 1
            raise ClusterError("ServiceUnavailable")
        return self._alerts


def test_capture_survives_a_prometheus_outage():
    fault = _fault(name="X", match={}, min_active="1s", timeout="5s")
    alert = {"labels": {"alertname": "X"}, "state": "firing", "activeAt": _ts(10)}
    since = datetime.now(UTC) - timedelta(seconds=30)
    assert capture_alert(Flaky(2, [alert]), fault, since, poll_s=0)["labels"]["alertname"] == "X"


def test_baseline_reports_cluster_errors_instead_of_raising():
    from faults.runner import baseline_problems

    class Down:
        def get_json(self, *a, **kw):
            raise ClusterError("Error from server (ServiceUnavailable)")

    assert baseline_problems(Down())[0].startswith("cluster API unavailable")


def test_baseline_counts_exporter_alerts_but_skips_gone_pods():
    from faults.runner import baseline_problems

    ksm = {"namespace": "inference", "pod": "monitoring-kube-state-metrics-ff7ff689b-gbgwz",
           "service": "monitoring-kube-state-metrics"}
    alerts = [
        {"labels": {"alertname": "KubeHpaMaxedOut", "horizontalpodautoscaler": "web", **ksm}, "state": "pending"},
        {"labels": {"alertname": "KubePodCrashLooping", "namespace": "inference", "pod": "web-gone"}, "state": "pending"},
    ]

    class Cluster:
        def get_json(self, *a, **kw):
            return {"items": []}

        def query(self, q):
            return [{"value": [0, "1"]}]

        def alerts(self):
            return alerts

    problems = baseline_problems(Cluster())
    assert len(problems) == 1 and problems[0].startswith("alert KubeHpaMaxedOut")
