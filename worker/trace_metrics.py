"""Stage 7 on the cluster: each investigation's cost and latency as Prometheus metrics.

Scraped through the worker's ServiceMonitor; graphed by the Grafana dashboard in
deploy/agent/dashboard.yaml (p95 latency, $/run, tokens, model vs tool time,
tool calls). The numbers come from agent.trace, the same summary evals/run.py
reports from recorded runs, so cluster and evals agree on what is measured.
"""

from __future__ import annotations

from typing import Any

from prometheus_client import Counter, Histogram

from agent.trace import trace

SECONDS_BUCKETS = (1, 2.5, 5, 10, 15, 20, 30, 45, 60, 90, 120, 300)

INVESTIGATIONS = Counter("agent_investigations_total", "Investigations finished, by stop reason", ["stop"])
WALL = Histogram("agent_investigation_seconds", "Wall time of one investigation", buckets=SECONDS_BUCKETS)
MODEL = Histogram("agent_investigation_model_seconds", "Time one investigation spent waiting for the model",
                  buckets=SECONDS_BUCKETS)
COST = Histogram("agent_investigation_cost_usd", "Model cost of one investigation at list price",
                 buckets=(0.001, 0.0025, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.03, 0.05, 0.1))
TOKENS = Counter("agent_tokens_total", "Model tokens, by direction", ["direction"])
MODEL_CALLS = Counter("agent_model_calls_total", "Model calls")
TOOL_CALLS = Counter("agent_tool_calls_total", "Tool calls, by tool, caller (spine or model) and result",
                     ["tool", "by", "ok"])


def observe(result: dict[str, Any]) -> None:
    t = trace(result)
    INVESTIGATIONS.labels(t.stop).inc()
    WALL.observe(t.wall_s)
    MODEL.observe(t.model_s)
    if t.cost_usd is not None:
        COST.observe(t.cost_usd)
    TOKENS.labels("input").inc(t.input_tokens)
    TOKENS.labels("output").inc(t.output_tokens)
    MODEL_CALLS.inc(t.model_calls)
    for (tool, by, ok), n in t.tool_calls.items():
        TOOL_CALLS.labels(tool, by, str(ok).lower()).inc(n)
