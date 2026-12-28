"""The fixed spine, with stand-in tools that keep the real argument schemas."""

import pytest

from agent.errors import requires_human
from agent.evidence import EvidenceLog
from agent.spine import PodInfo, Target, resolve_target, run_spine
from agent.tools.base import Tool, ToolRegistry
from agent.tools.describe_resource import DescribeArgs
from agent.tools.get_pod_logs import LogsArgs
from agent.tools.list_events import EventsArgs
from agent.tools.list_recent_deploys import DeploysArgs
from agent.tools.list_resources import ListArgs
from agent.tools.prometheus_query import PromArgs


def stub(tool_name, args_cls, fail=None):
    class Stub(Tool):
        name = tool_name
        description = "stub"
        Args = args_cls

        def run(self, args):
            if fail is not None:
                raise fail
            return "ok"

    return Stub()


def registry(fail_tool=None, fail=None):
    tools = [
        ("describe_resource", DescribeArgs),
        ("list_events", EventsArgs),
        ("get_pod_logs", LogsArgs),
        ("prometheus_query", PromArgs),
        ("list_recent_deploys", DeploysArgs),
        ("list_resources", ListArgs),
    ]
    return ToolRegistry(
        [stub(n, a, fail if n == fail_tool else None) for n, a in tools],
        namespaces=["inference", "monitoring"],
    )


class Picker:
    def __init__(self, pods):
        self._pods = pods
        self.asked = []

    def pods(self, target):
        self.asked.append(target)
        return self._pods


HEALTHY = PodInfo("web-1", True, {"web": 0})
CRASHING = PodInfo("web-2", False, {"web": 3, "sidecar": 0})


def calls(result):
    return [(o.tool, o.evidence.args if o.evidence else None) for o in result.outcomes]


# ---- target resolution ----

@pytest.mark.parametrize(
    "labels,target",
    [
        ({"alertname": "KubePodCrashLooping", "namespace": "inference", "pod": "web-2", "deployment": "web"},
         Target("Pod", "web-2", "inference")),
        ({"namespace": "inference", "deployment": "web"}, Target("Deployment", "web", "inference")),
        ({"namespace": "inference", "horizontalpodautoscaler": "web"}, Target("HorizontalPodAutoscaler", "web", "inference")),
        ({"namespace": "batch", "job_name": "nightly"}, Target("Job", "nightly", "batch")),
        ({"node": "agent-dev-worker"}, Target("Node", "agent-dev-worker", None)),
        ({"pod": "web-2"}, None),  # a pod without a namespace can't be found
        ({"alertname": "KubeAPIErrorBudgetBurn"}, None),
    ],
)
def test_resolve_target(labels, target):
    assert resolve_target(labels) == target


# ---- the spine ----

def test_pod_alert_full_spine_all_calls_valid():
    picker = Picker([CRASHING])
    ev = EvidenceLog()
    labels = {"namespace": "inference", "pod": "web-2", "container": "web"}
    result = run_spine(labels, registry(), picker, ev)

    assert [t for t, _ in calls(result)] == [
        "describe_resource", "list_events", "get_pod_logs", "get_pod_logs",
        "prometheus_query", "prometheus_query", "list_recent_deploys",
    ]
    assert all(o.valid for o in result.outcomes)  # code never makes a malformed call
    assert [e.id for e in ev] == ["E1", "E2", "E3", "E4", "E5", "E6", "E7"]
    logs = [a for t, a in calls(result) if t == "get_pod_logs"]
    assert logs[0]["container"] == "web" and not logs[0]["previous"]
    assert logs[1]["previous"]  # it restarted: read the crashed instance too
    events = calls(result)[1][1]
    assert events["kind"] == "Pod" and events["name"] == "web-2"


def test_deployment_alert_reads_the_worst_pod():
    picker = Picker([HEALTHY, CRASHING])
    result = run_spine({"namespace": "inference", "deployment": "web"}, registry(), picker, EvidenceLog())
    logs = [a for t, a in calls(result) if t == "get_pod_logs"]
    assert {a["pod"] for a in logs} == {"web-2"}
    assert calls(result)[1][1]["warnings_only"] is True  # namespace warnings, not one object
    query = next(a for t, a in calls(result) if t == "prometheus_query")["query"]
    assert 'pod=~"web-1|web-2"' in query


def test_healthy_single_container_pod_reads_logs_once():
    result = run_spine({"namespace": "inference", "pod": "web-1"}, registry(), Picker([HEALTHY]), EvidenceLog())
    logs = [a for t, a in calls(result) if t == "get_pod_logs"]
    assert len(logs) == 1 and logs[0]["container"] is None


def test_node_alert():
    picker = Picker([])
    result = run_spine({"node": "agent-dev-worker"}, registry(), picker, EvidenceLog())
    assert [t for t, _ in calls(result)] == ["describe_resource", "prometheus_query"]
    assert picker.asked == []


def test_no_target_does_nothing():
    result = run_spine({"alertname": "KubeAPIErrorBudgetBurn"}, registry(), Picker([]), EvidenceLog())
    assert result.target is None and result.outcomes == [] and result.notes


def test_namespace_not_allowed_makes_no_calls():
    result = run_spine({"namespace": "default", "pod": "x"}, registry(), Picker([]), EvidenceLog())
    assert result.outcomes == [] and "allowlist" in result.notes[0]


def test_no_pods_skips_logs_and_metrics_but_not_context():
    # A workload scaled to 0 has no pods: what changed and what scales it matter most then.
    result = run_spine({"namespace": "inference", "deployment": "web"}, registry(), Picker([]), EvidenceLog())
    assert calls(result) == [
        ("describe_resource", {"kind": "Deployment", "name": "web", "namespace": "inference"}),
        ("list_events", {"namespace": "inference", "kind": None, "name": None, "since": "1h",
                         "warnings_only": True, "limit": 50}),
        ("list_recent_deploys", {"namespace": "inference", "deployment": None, "since": "24h"}),
        ("list_resources", {"kind": "HorizontalPodAutoscaler", "namespace": "inference"}),
        ("list_resources", {"kind": "ScalingPolicy", "namespace": "inference"}),
    ]
    assert "no pods" in result.notes[0]


def test_context_steps_by_target_kind():
    def context(labels):
        result = run_spine(labels, registry(), Picker([HEALTHY]), EvidenceLog())
        return [(t, (a or {}).get("kind")) for t, a in calls(result)][-4:]

    svc = context({"alertname": "PatientServiceFailing", "namespace": "inference", "service": "web"})
    assert svc == [("list_recent_deploys", None), ("list_resources", "HorizontalPodAutoscaler"),
                   ("list_resources", "ScalingPolicy"), ("list_resources", "NetworkPolicy")]
    pod = context({"namespace": "inference", "pod": "web-1"})
    assert pod[-1] == ("list_recent_deploys", None) and ("list_resources", "HorizontalPodAutoscaler") not in pod


def test_requires_human_halts_the_spine():
    reg = registry(fail_tool="describe_resource", fail=requires_human("HTTP 403: forbidden"))
    result = run_spine({"namespace": "inference", "pod": "web-2"}, reg, Picker([CRASHING]), EvidenceLog())
    assert len(result.outcomes) == 1 and result.halted


def test_dotted_pod_names_are_escaped_in_promql():
    picker = Picker([PodInfo("web.v2-1", True, {"web": 0})])
    result = run_spine({"namespace": "inference", "pod": "web.v2-1"}, registry(), picker, EvidenceLog())
    query = next(a for t, a in calls(result) if t == "prometheus_query")["query"]
    assert r'pod=~"web\\.v2-1"' in query


@pytest.mark.parametrize(
    "extra,target",
    [
        ({"deployment": "sentiment-api"}, Target("Deployment", "sentiment-api", "inference")),
        ({"job_name": "report-builder"}, Target("Job", "report-builder", "inference")),
    ],
)
def test_exporter_pod_label_is_not_the_target(extra, target):
    # recorded: KubeDeploymentRolloutStuck / KubeJobFailed from kube-state-metrics
    labels = {"namespace": "inference", "job": "kube-state-metrics", "container": "kube-state-metrics",
              "pod": "monitoring-kube-state-metrics-ff7ff689b-gbgwz",
              "service": "monitoring-kube-state-metrics", **extra}
    assert resolve_target(labels) == target


def test_pod_matching_service_prefix_is_kept_when_nothing_more_specific():
    labels = {"namespace": "inference", "pod": "web-6c9f-abcde", "service": "web"}
    assert resolve_target(labels) == Target("Pod", "web-6c9f-abcde", "inference")


def test_service_alert_resolves_to_service_only_when_nothing_more_specific():
    assert resolve_target({"alertname": "PatientServiceFailing", "namespace": "inference", "service": "model-server"}) \
        == Target("Service", "model-server", "inference")
    # kube-state-metrics alerts name their scrape service too; the pod wins
    assert resolve_target({"namespace": "inference", "pod": "web-1", "service": "monitoring-kube-state-metrics"}) \
        == Target("Pod", "web-1", "inference")
