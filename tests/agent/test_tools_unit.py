"""Tool logic without a cluster: error mapping, formatting, diffs, Prometheus parsing."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import httpx
import pytest
import urllib3
from kubernetes.client.exceptions import ApiException

from agent.errors import ErrorKind, ToolError
from agent.evidence import EvidenceLog
from agent.tools.base import ToolRegistry
from agent.tools.describe_resource import DescribeArgs, DescribeResource
from agent.tools.k8s import K8s, clean_object
from agent.tools.list_events import ListEvents
from agent.tools.list_recent_deploys import template_diff
from agent.tools.prometheus_query import Prometheus, PrometheusQuery

NAMESPACES = ["inference", "monitoring"]


def fake_k8s(**apis) -> K8s:
    """A K8s whose API groups are stand-ins; only `call` and `to_dict` logic is real."""
    from kubernetes import client

    k = K8s.from_api_client(client.ApiClient())
    return K8s(**{**k.__dict__, **apis})


def api_exc(status: int, message: str = "boom", headers=None) -> ApiException:
    e = ApiException(status=status, reason="Reason")
    e.body = json.dumps({"kind": "Status", "message": message})
    e.headers = headers or {}
    return e


# ---- K8s.call: every failure becomes a typed error ----

@pytest.mark.parametrize(
    "exc,kind",
    [
        (api_exc(404, 'pods "x" not found'), ErrorKind.PERMANENT),
        (api_exc(403, "forbidden"), ErrorKind.REQUIRES_HUMAN),
        (api_exc(401), ErrorKind.REQUIRES_HUMAN),
        (api_exc(429), ErrorKind.TRANSIENT),
        (api_exc(503), ErrorKind.TRANSIENT),
        (ApiException(status=0, reason="no response"), ErrorKind.TRANSIENT),
        (urllib3.exceptions.ReadTimeoutError(None, "/", "read timed out"), ErrorKind.TRANSIENT),
        (urllib3.exceptions.MaxRetryError(None, "/"), ErrorKind.TRANSIENT),
        (ConnectionRefusedError("refused"), ErrorKind.TRANSIENT),
    ],
)
def test_k8s_call_classifies_failures(exc, kind):
    def fn(*a, **kw):
        raise exc

    with pytest.raises(ToolError) as info:
        fake_k8s().call(fn)
    assert info.value.kind is kind


def test_k8s_call_uses_status_message_and_retry_after():
    def fn(*a, **kw):
        raise api_exc(429, "too many requests", {"Retry-After": "5"})

    with pytest.raises(ToolError) as info:
        fake_k8s().call(fn)
    assert "too many requests" in info.value.message
    assert info.value.retry_after == 5


def test_k8s_call_passes_timeout():
    seen = {}

    def fn(*a, **kw):
        seen.update(kw)
        return "ok"

    assert fake_k8s().call(fn, "x") == "ok"
    assert seen["_request_timeout"] == 10.0


# ---- describe_resource ----

def test_describe_scope_rules():
    DescribeArgs(kind="Node", name="n1")
    DescribeArgs(kind="Pod", name="p", namespace="inference")
    with pytest.raises(ValueError):
        DescribeArgs(kind="Node", name="n1", namespace="inference")
    with pytest.raises(ValueError):
        DescribeArgs(kind="Pod", name="p")


def test_describe_rejects_secret_and_optional_namespace_schema():
    reg = ToolRegistry([DescribeResource(fake_k8s())], namespaces=NAMESPACES)
    out = reg.call("describe_resource", {"kind": "Secret", "name": "db", "namespace": "inference"}, EvidenceLog())
    assert not out.valid
    ns = reg.specs()[0]["input_schema"]["properties"]["namespace"]
    string_branch = next(b for b in ns["anyOf"] if b.get("type") == "string")
    assert string_branch["enum"] == NAMESPACES
    assert {"type": "null"} in ns["anyOf"]


def test_describe_404_says_what_is_missing():
    def read(*a, **kw):
        raise api_exc(404, 'pods "web-1" not found')

    tool = DescribeResource(fake_k8s(core=NS(read_namespaced_pod=read)))
    reg = ToolRegistry([tool], namespaces=NAMESPACES)
    out = reg.call("describe_resource", {"kind": "Pod", "name": "web-1", "namespace": "inference"}, EvidenceLog())
    assert out.error_kind is ErrorKind.PERMANENT
    assert out.for_model["untrusted_data"] == "Pod inference/web-1 not found"


def test_clean_object_drops_noise_and_puts_status_first():
    obj = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "p",
            "managedFields": [{"x": 1}],
            "resourceVersion": "123",
            "uid": "u",
            "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{...}"},
        },
        "spec": {"containers": []},
        "status": {"phase": "Running"},
    }
    out = clean_object(obj)
    assert list(out) == ["kind", "metadata", "status", "spec"]
    assert out["metadata"] == {"name": "p"}


# ---- list_events ----

def _event(minutes_ago, reason, kind="Pod", name="web-1", type_="Warning", count=1, msg="m"):
    t = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return NS(
        type=type_, reason=reason, message=msg, count=count, series=None,
        last_timestamp=t, event_time=None, first_timestamp=t,
        metadata=NS(creation_timestamp=t),
        involved_object=NS(kind=kind, name=name),
    )


def test_events_window_order_and_selector():
    seen = {}

    def list_ev(ns, **kw):
        seen.update(kw, ns=ns)
        return NS(items=[_event(5, "BackOff", count=4), _event(120, "Old"), _event(30, "OOMKilling")])

    tool = ListEvents(fake_k8s(core=NS(list_namespaced_event=list_ev)))
    reg = ToolRegistry([tool], namespaces=NAMESPACES)
    out = reg.call("list_events", {"namespace": "inference", "kind": "Pod", "name": "web-1"}, EvidenceLog())
    text = out.for_model["untrusted_data"]
    assert seen["field_selector"] == "involvedObject.kind=Pod,involvedObject.name=web-1"
    assert "Old" not in text  # outside the default 1h window
    assert text.index("OOMKilling") < text.index("BackOff")  # oldest first
    assert "(x4)" in text


def test_events_none():
    tool = ListEvents(fake_k8s(core=NS(list_namespaced_event=lambda ns, **kw: NS(items=[]))))
    out = ToolRegistry([tool], namespaces=NAMESPACES).call("list_events", {"namespace": "inference"}, EvidenceLog())
    assert out.for_model["untrusted_data"].endswith(": none")


# ---- list_recent_deploys: the template diff ----

def _template(image="app:v1", mem="512Mi", env=None, restarted=None):
    return {
        "metadata": {
            "labels": {"app": "web", "pod-template-hash": image[-2:]},
            "annotations": {"kubectl.kubernetes.io/restartedAt": restarted} if restarted else None,
        },
        "spec": {
            "containers": [
                {
                    "name": "web",
                    "image": image,
                    "resources": {"limits": {"memory": mem}},
                    "env": env or [{"name": "MODE", "value": "prod"}],
                }
            ]
        },
    }


def test_diff_finds_image_limit_and_env_changes():
    changes = template_diff(
        _template(),
        _template(image="app:v2", mem="128Mi", env=[{"name": "MODE", "value": "debug"}, {"name": "X", "value": "1"}]),
    )
    assert "~ spec.containers[web].image: app:v1 -> app:v2" in changes
    assert "~ spec.containers[web].resources.limits.memory: 512Mi -> 128Mi" in changes
    assert "~ spec.containers[web].env[MODE].value: prod -> debug" in changes
    assert "+ spec.containers[web].env[X].value: 1" in changes
    assert not any("pod-template-hash" in c for c in changes)


def test_diff_restart_and_identical():
    assert template_diff(_template(), _template()) == []
    changes = template_diff(_template(), _template(restarted="2026-12-25T10:00:00Z"))
    assert changes == ["+ annotations.kubectl.kubernetes.io/restartedAt: 2026-12-25T10:00:00Z"]


def test_diff_ignores_order_of_named_items():
    a = _template(env=[{"name": "A", "value": "1"}, {"name": "B", "value": "2"}])
    b = _template(env=[{"name": "B", "value": "2"}, {"name": "A", "value": "1"}])
    assert template_diff(a, b) == []


# ---- prometheus_query ----

def prom_tool(handler) -> ToolRegistry:
    prom = Prometheus("http://prom", transport=httpx.MockTransport(handler))
    return ToolRegistry([PrometheusQuery(prom)], namespaces=NAMESPACES)


def run_prom(handler, **args):
    return prom_tool(handler).call("prometheus_query", args, EvidenceLog())


def test_prom_instant_vector():
    def handler(req):
        assert req.url.path == "/api/v1/query"
        assert req.url.params["timeout"] == "9s"
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": {"__name__": "up", "job": "a"}, "value": [1, "1"]},
            {"metric": {"__name__": "up", "job": "b"}, "value": [1, "0.123456"]},
        ]}})

    text = run_prom(handler, query="up").for_model["untrusted_data"]
    assert 'up{job="a"} => 1' in text and 'up{job="b"} => 0.1235' in text


def test_prom_range_is_summarised_and_step_bounded():
    def handler(req):
        p = req.url.params
        assert req.url.path == "/api/v1/query_range"
        assert int(p["step"]) == 60  # 1h / 60 points
        values = [[1_700_000_000 + i * 60, str(i)] for i in range(61)]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": {"pod": "web-1"}, "values": values},
        ]}})

    text = run_prom(handler, query="x", lookback="1h").for_model["untrusted_data"]
    assert "last=60 min=0 max=60 points=61" in text
    assert text.count("=") < 40  # samples, not all 61 points


def test_prom_empty_result_is_ok_not_error():
    out = run_prom(lambda req: httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}}), query="nope")
    assert out.error_kind is None and "no series matched" in out.for_model["untrusted_data"]


@pytest.mark.parametrize(
    "response,kind",
    [
        (httpx.Response(400, json={"status": "error", "errorType": "bad_data", "error": "parse error"}), ErrorKind.PERMANENT),
        (httpx.Response(422, json={"status": "error", "errorType": "execution", "error": "many-to-many"}), ErrorKind.PERMANENT),
        (httpx.Response(503, json={"status": "error", "errorType": "timeout", "error": "query timed out"}), ErrorKind.TRANSIENT),
        (httpx.Response(502, text="<html>bad gateway</html>"), ErrorKind.TRANSIENT),
    ],
)
def test_prom_errors_are_typed(response, kind):
    assert run_prom(lambda req: response, query="up").error_kind is kind


def test_prom_connection_refused_is_transient():
    def handler(req):
        raise httpx.ConnectError("refused")

    assert run_prom(handler, query="up").error_kind is ErrorKind.TRANSIENT


@pytest.mark.parametrize("lookback", ["25h", "0m", "1d", "90"])
def test_prom_lookback_capped(lookback):
    assert not run_prom(lambda req: None, query="up", lookback=lookback).valid


# ---- list_resources (agent v1) ----

def _list_tool(**apis):
    from agent.tools.list_resources import ListResources
    return ListResources(fake_k8s(**apis))


def test_list_resources_one_line_per_object_sorted():
    from kubernetes import client

    pols = client.V1NetworkPolicyList(items=[
        client.V1NetworkPolicy(metadata=client.V1ObjectMeta(name=n, creation_timestamp=datetime.now(UTC)),
                               spec=client.V1NetworkPolicySpec(pod_selector=client.V1LabelSelector(match_labels=sel),
                                                               policy_types=["Ingress"]))
        for n, sel in (("z-allow-all", None), ("model-server-ingress", {"app": "model-server"}))])
    tool = _list_tool(networking=NS(list_namespaced_network_policy=lambda ns, **kw: pols))
    out = ToolRegistry([tool], namespaces=NAMESPACES).call(
        "list_resources", {"kind": "NetworkPolicy", "namespace": "inference"}, EvidenceLog())
    text = out.evidence.content
    assert out.valid and text.splitlines()[0] == "NetworkPolicy in inference: 2"
    assert "- model-server-ingress: pods app=model-server, types Ingress" in text
    assert "- z-allow-all: pods all in namespace" in text
    assert text.index("model-server-ingress") < text.index("z-allow-all")


def test_list_resources_summaries():
    from agent.tools.list_resources import summary

    svc = {"spec": {"ports": [{"port": 80, "targetPort": 8080, "protocol": "TCP"}], "selector": {"app": "s"}}}
    assert summary("Service", svc) == "ClusterIP, ports 80->8080/TCP, selector app=s"
    rb = {"roleRef": {"kind": "Role", "name": "r"},
          "subjects": [{"kind": "ServiceAccount", "namespace": "x", "name": "sa"}]}
    assert summary("RoleBinding", rb) == "Role r -> ServiceAccount x/sa"
    pod = {"spec": {"containers": [{}]}, "status": {"phase": "Pending", "containerStatuses": [
        {"ready": False, "restartCount": 2, "state": {"waiting": {"reason": "ImagePullBackOff"}}}]}}
    assert summary("Pod", pod) == "Pending, ready 0/1, restarts 2, waiting ImagePullBackOff"


def test_list_resources_empty_and_scope():
    from kubernetes import client

    from agent.tools.list_resources import ListArgs

    tool = _list_tool(rbac=NS(list_namespaced_role=lambda ns, **kw: client.V1RoleList(items=[])))
    reg = ToolRegistry([tool], namespaces=NAMESPACES)
    assert reg.call("list_resources", {"kind": "Role", "namespace": "inference"},
                    EvidenceLog()).evidence.content == "Role in inference: none"
    with pytest.raises(ValueError):
        ListArgs(kind="Node", namespace="inference")
    with pytest.raises(ValueError):  # no allowlist in context: no namespace to spread over
        ListArgs(kind="Pod")


def test_list_resources_without_namespace_spans_the_allowlist():
    """v2.1: v2's model sent namespace null for ResourceQuota/PVC and was refused."""
    from kubernetes import client

    asked = []

    def quotas(ns, **kw):
        asked.append(ns)
        items = [client.V1ResourceQuota(metadata=client.V1ObjectMeta(name="q", namespace=ns),
                                        spec=client.V1ResourceQuotaSpec(hard={"pods": "2"}))] if ns == "inference" else []
        return client.V1ResourceQuotaList(items=items)

    tool = _list_tool(core=NS(list_namespaced_resource_quota=quotas))
    out = ToolRegistry([tool], namespaces=NAMESPACES).call(
        "list_resources", {"kind": "ResourceQuota", "namespace": None}, EvidenceLog())
    assert out.valid
    assert sorted(asked) == sorted(NAMESPACES)
    assert out.evidence.content.splitlines()[1].startswith("- inference/q: pods ?/2")
    assert "incident-agent" not in out.evidence.content


def test_limit_range_and_cluster_rbac_kinds():
    from kubernetes import client

    from agent.tools.list_resources import summary

    lr = {"spec": {"limits": [{"type": "Container", "default": {"memory": "64Mi", "cpu": "100m"},
                               "max": {"memory": "128Mi"}}]}}
    assert summary("LimitRange", lr) == "Container: default cpu=100m memory=64Mi, max memory=128Mi"
    assert summary("LimitRange", {"spec": {}}) == "no limits"
    crb = {"roleRef": {"kind": "ClusterRole", "name": "view"},
           "subjects": [{"kind": "ServiceAccount", "namespace": "inference", "name": "sa"}]}
    assert summary("ClusterRoleBinding", crb) == "ClusterRole view -> ServiceAccount inference/sa"

    roles = client.V1ClusterRoleList(items=[client.V1ClusterRole(metadata=client.V1ObjectMeta(name="view"), rules=[])])
    tool = _list_tool(rbac=NS(list_cluster_role=lambda **kw: roles))
    reg = ToolRegistry([tool], namespaces=NAMESPACES)
    assert reg.call("list_resources", {"kind": "ClusterRole"}, EvidenceLog()).evidence.content.startswith(
        "ClusterRole (cluster): 1\n- view: 0 rule(s)")
    assert not reg.call("list_resources", {"kind": "ClusterRole", "namespace": "inference"}, EvidenceLog()).valid


def test_describe_role():
    from kubernetes import client

    role = client.V1Role(metadata=client.V1ObjectMeta(name="r", namespace="inference"),
                         rules=[client.V1PolicyRule(api_groups=[""], resources=["pods"], verbs=["get"])])
    tool = DescribeResource(fake_k8s(rbac=NS(read_namespaced_role=lambda n, ns, **kw: role)))
    out = ToolRegistry([tool], namespaces=NAMESPACES).call(
        "describe_resource", {"kind": "Role", "name": "r", "namespace": "inference"}, EvidenceLog())
    assert out.valid and "rules:" in out.evidence.content and "- pods" in out.evidence.content


def test_list_summaries_flag_hidden_problems_v1_1():
    from agent.tools.list_resources import summary

    # The v1 miss: a capped HPA looked healthy ("desired 1") on one line.
    hpa = {"spec": {"scaleTargetRef": {"kind": "Deployment", "name": "s"}, "minReplicas": 1, "maxReplicas": 1,
                    "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"averageUtilization": 70}}}]},
           "status": {"currentReplicas": 1, "desiredReplicas": 1,
                      "currentMetrics": [{"type": "Resource", "resource": {"name": "cpu",
                                                                           "current": {"averageUtilization": 398}}}],
                      "conditions": [{"type": "AbleToScale", "status": "True", "reason": "ReadyForNewScale"},
                                     {"type": "ScalingLimited", "status": "True", "reason": "TooManyReplicas"}]}}
    line = summary("HorizontalPodAutoscaler", hpa)
    assert "cpu 398%/70%" in line and line.endswith("PROBLEM ScalingLimited=True(TooManyReplicas)")

    dep = {"spec": {"replicas": 1}, "status": {"readyReplicas": 0, "conditions": [
        {"type": "Available", "status": "False", "reason": "MinimumReplicasUnavailable"},
        {"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}]}}
    assert summary("Deployment", dep) == ("ready 0/1; PROBLEM Available=False(MinimumReplicasUnavailable), "
                                          "Progressing=False(ProgressDeadlineExceeded)")
    pod = {"spec": {"containers": [{}]}, "status": {"phase": "Running", "containerStatuses": [
        {"ready": True, "restartCount": 3, "state": {"running": {}}, "lastState": {"terminated": {"reason": "OOMKilled"}}}]}}
    assert summary("Pod", pod) == "Running, ready 1/1, restarts 3, last exit OOMKilled"
    node = {"spec": {"taints": [{"key": "dedicated", "effect": "NoSchedule"}]},
            "status": {"conditions": [{"type": "Ready", "status": "True"},
                                      {"type": "MemoryPressure", "status": "False"}]}}
    assert summary("Node", node) == "Ready=True, unschedulable False, taints dedicated:NoSchedule"
    healthy = {"spec": {"replicas": 2}, "status": {"readyReplicas": 2, "conditions": [
        {"type": "Available", "status": "True"}, {"type": "Progressing", "status": "True"}]}}
    assert "PROBLEM" not in summary("Deployment", healthy)
