"""prometheus_query: run PromQL against the cluster's Prometheus.

Instant query by default ("what is the value now"); with lookback set, a range
query over the last lookback, summarised per series (last/min/max plus a few
samples), because raw points would waste the token budget.
"""

from __future__ import annotations

import math
import time
from typing import Any

import httpx
from pydantic import Field

from agent.errors import from_http_status, from_network, from_prometheus, permanent
from agent.tools.base import Tool, ToolArgs
from agent.tools.fields import Duration, duration_seconds

MAX_SERIES = 20
SAMPLES_PER_SERIES = 12
POINTS_PER_SERIES = 60  # sets the range-query step
MIN_STEP_S = 15  # the scrape interval: a smaller step only repeats points


class PromArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=2000, description="PromQL expression")
    lookback: Duration | None = Field(
        default=None,
        description="if set, a range query over the last lookback (e.g. 30m, 6h); "
        "if omitted, an instant query at now",
    )


class Prometheus:
    """A minimal Prometheus HTTP API client that raises typed errors."""

    def __init__(self, base_url: str, *, timeout: float = 10.0, transport: httpx.BaseTransport | None = None):
        self.timeout = timeout
        self.http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)

    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        # Ask Prometheus to give up just before our own client does, so a slow
        # query comes back as errorType "timeout" instead of a dropped connection.
        params = {**params, "timeout": f"{max(self.timeout - 1, 1):g}s"}
        try:
            resp = self.http.get(path, params=params)
        except httpx.TransportError as e:
            raise from_network(e) from e
        try:
            body = resp.json()
        except ValueError:
            raise from_http_status(resp.status_code, resp.text[:300] or resp.reason_phrase) from None
        if body.get("status") != "success":
            raise from_prometheus(
                str(body.get("errorType", "unknown")),
                str(body.get("error", "")),
                status=resp.status_code,
            )
        return body


class PrometheusQuery(Tool):
    name = "prometheus_query"
    description = (
        "Run a PromQL query against the cluster's Prometheus. Without lookback: the "
        "current value of each series. With lookback (e.g. 30m): each series over that "
        "window, summarised as last/min/max and ~12 samples. Useful metrics: "
        "container_memory_working_set_bytes, kube_pod_container_status_restarts_total, "
        "kube_pod_container_status_last_terminated_reason, container_cpu_usage_seconds_total, "
        "kube_deployment_status_replicas_available, up, ALERTS. An empty result means no "
        "series matched: the metric name or a label may be wrong."
    )
    Args = PromArgs
    max_output_tokens = 2000
    keep = "head"

    def __init__(self, prom: Prometheus):
        self.prom = prom

    def run(self, args: PromArgs) -> str:
        now = time.time()
        if args.lookback is None:
            body = self.prom.get("/api/v1/query", {"query": args.query, "time": now})
        else:
            window = duration_seconds(args.lookback)
            step = max(MIN_STEP_S, window // POINTS_PER_SERIES)
            body = self.prom.get(
                "/api/v1/query_range",
                {"query": args.query, "start": now - window, "end": now, "step": step},
            )
        data = body.get("data") or {}
        out = _format(data.get("resultType"), data.get("result"), args)
        warnings = body.get("warnings") or []
        if warnings:
            out += "\nprometheus warnings: " + "; ".join(map(str, warnings))
        return out


def _format(result_type: str | None, result: Any, args: PromArgs) -> str:
    if result_type == "scalar":
        return f"scalar: {_num(result[1])}"
    if result_type == "string":
        return f"string: {result[1]}"
    if result_type not in ("vector", "matrix"):
        raise permanent(f"unexpected Prometheus result type {result_type!r}")
    if not result:
        return "no series matched (the metric may not exist, or the label filters match nothing)"

    shown = result[:MAX_SERIES]
    kind = "instant" if result_type == "vector" else f"range over last {args.lookback}"
    lines = [f"{len(result)} series ({kind}){f', showing first {len(shown)}' if len(result) > len(shown) else ''}"]
    for series in shown:
        labels = _labels(series.get("metric") or {})
        if result_type == "vector":
            lines.append(f"{labels} => {_num(series['value'][1])}")
        else:
            lines.append(f"{labels} => {_summarise(series.get('values') or [])}")
    return "\n".join(lines)


def _labels(metric: dict[str, str]) -> str:
    name = metric.get("__name__", "")
    rest = ", ".join(f'{k}="{v}"' for k, v in sorted(metric.items()) if k != "__name__")
    return f"{name}{{{rest}}}"


def _num(raw: str) -> str:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return str(raw)
    if math.isnan(v) or math.isinf(v):
        return str(v)
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return f"{v:.4g}"


def _summarise(values: list[list[Any]]) -> str:
    if not values:
        return "no points"
    nums = [float(v) for _, v in values]
    finite = [v for v in nums if not (math.isnan(v) or math.isinf(v))] or nums
    stride = max(1, math.ceil(len(values) / SAMPLES_PER_SERIES))
    picked = values[::stride]
    if picked[-1] is not values[-1]:
        picked.append(values[-1])
    samples = " ".join(
        f"{time.strftime('%H:%M', time.gmtime(float(t)))}={_num(v)}" for t, v in picked
    )
    return (
        f"last={_num(values[-1][1])} min={_num(str(min(finite)))} max={_num(str(max(finite)))} "
        f"points={len(values)} | {samples} (UTC)"
    )
