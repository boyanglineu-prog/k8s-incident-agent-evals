"""The agent's read-only tools (five in v0; list_resources added in v1)."""

from __future__ import annotations

from agent.config import AgentSettings
from agent.tools.base import Tool, ToolRegistry
from agent.tools.describe_resource import DescribeResource
from agent.tools.get_pod_logs import GetPodLogs
from agent.tools.k8s import K8s
from agent.tools.list_events import ListEvents
from agent.tools.list_recent_deploys import ListRecentDeploys
from agent.tools.list_resources import ListResources
from agent.tools.prometheus_query import Prometheus, PrometheusQuery

# The tool classes, in the order build_tools() creates them (agent/version.py
# fingerprints their names, descriptions and schemas).
TOOL_CLASSES: list[type[Tool]] = [DescribeResource, ListEvents, GetPodLogs, PrometheusQuery, ListRecentDeploys,
                                  ListResources]


def build_tools(k8s: K8s, prom: Prometheus) -> list[Tool]:
    return [
        DescribeResource(k8s),
        ListEvents(k8s),
        GetPodLogs(k8s),
        PrometheusQuery(prom),
        ListRecentDeploys(k8s),
        ListResources(k8s),
    ]


def build_registry(settings: AgentSettings | None = None) -> ToolRegistry:
    s = settings or AgentSettings()
    k8s = K8s.from_settings(s)
    prom = Prometheus(s.prometheus_url, timeout=s.request_timeout_s)
    return ToolRegistry(build_tools(k8s, prom), namespaces=s.namespaces)
