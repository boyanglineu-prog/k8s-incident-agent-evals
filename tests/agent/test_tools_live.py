"""Every tool against a real cluster, as the agent's read-only identity.

Skipped unless AGENT_TEST_CONTEXT is set. Needs deploy/rbac.yaml applied and
Prometheus reachable:

    kubectl --context kind-agent-dev -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 19090:9090
    AGENT_TEST_CONTEXT=kind-agent-dev AGENT_TEST_PROMETHEUS_URL=http://127.0.0.1:19090 \
        .venv/bin/python -m pytest -q tests/agent/test_tools_live.py
"""

import os

import pytest

from agent.config import AgentSettings
from agent.errors import ErrorKind
from agent.evidence import EvidenceLog
from agent.tools import build_registry

CONTEXT = os.environ.get("AGENT_TEST_CONTEXT")
pytestmark = pytest.mark.skipif(not CONTEXT, reason="set AGENT_TEST_CONTEXT to run against a cluster")
AGENT = "system:serviceaccount:incident-agent:incident-agent"


@pytest.fixture(scope="module")
def reg():
    return build_registry(
        AgentSettings(
            kube_context=CONTEXT,
            kube_impersonate=AGENT,
            prometheus_url=os.environ.get("AGENT_TEST_PROMETHEUS_URL", "http://127.0.0.1:19090"),
            namespaces=["inference", "monitoring", "kube-system"],
        )
    )


@pytest.fixture(scope="module")
def pod(reg):
    out = reg.call("prometheus_query", {"query": 'kube_pod_info{namespace="inference",created_by_name=~"model-server.*"}'}, EvidenceLog())
    text = out.for_model["untrusted_data"]
    assert out.error_kind is None, text
    return text.split('pod="')[1].split('"')[0]


def ok(reg, tool, args):
    out = reg.call(tool, args, EvidenceLog())
    assert out.valid and out.error_kind is None, out.for_model
    return out.for_model["untrusted_data"]


def test_describe_pod(reg, pod):
    text = ok(reg, "describe_resource", {"kind": "Pod", "namespace": "inference", "name": pod})
    assert "containerStatuses" in text and "managedFields" not in text


@pytest.mark.parametrize(
    "kind,name",
    [("Deployment", "model-server"), ("Service", "model-server"),
     ("HorizontalPodAutoscaler", "sentiment-api"), ("ScalingPolicy", "model-server-scaler")],
)
def test_describe_kinds(reg, kind, name):
    ok(reg, "describe_resource", {"kind": kind, "namespace": "inference", "name": name})


def test_describe_node(reg):
    assert "nodeInfo" in ok(reg, "describe_resource", {"kind": "Node", "name": "agent-dev-worker"})


def test_events(reg):
    assert ok(reg, "list_events", {"namespace": "kube-system", "since": "24h"}).startswith("events in kube-system")


def test_logs(reg, pod):
    assert ok(reg, "get_pod_logs", {"namespace": "inference", "pod": pod, "max_lines": 20}).startswith("logs of")


def test_prometheus_range(reg):
    assert "series (range" in ok(reg, "prometheus_query", {"query": 'up{namespace="inference"}', "lookback": "15m"})


def test_deploys(reg):
    assert "Deployment inference/model-server" in ok(reg, "list_recent_deploys", {"namespace": "inference", "deployment": "model-server"})


def test_missing_pod_is_permanent(reg):
    out = reg.call("get_pod_logs", {"namespace": "inference", "pod": "does-not-exist"}, EvidenceLog())
    assert out.error_kind is ErrorKind.PERMANENT
