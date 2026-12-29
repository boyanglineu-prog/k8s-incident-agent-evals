"""Stage 7: the trace summary of one investigation, and the worker metrics built on it."""

from prometheus_client import REGISTRY

from agent.trace import trace
from worker import trace_metrics

RESULT = {
    "stop": "report", "wall_s": 12.0, "cost_usd": 0.01,
    "usage": {"input_tokens": 1000, "output_tokens": 50},
    "steps": [{"latency_s": 2.0}, {"latency_s": 3.5}],
    "evidence": [{"tool": "describe_resource", "by": "spine", "ok": True},
                 {"tool": "list_resources", "by": "model", "ok": True},
                 {"tool": "get_pod_logs", "by": "model", "ok": False}],
    "model_calls": [{"tool": "list_resources", "valid": True}, {"tool": "get_pod_logs", "valid": True},
                    {"tool": "list_resources", "valid": False}],
}


def test_trace_splits_time_and_counts_calls():
    t = trace(RESULT)
    assert (t.wall_s, t.model_s, t.other_s, t.model_calls) == (12.0, 5.5, 6.5, 2)
    assert (t.input_tokens, t.output_tokens, t.cost_usd) == (1000, 50, 0.01)
    assert t.tool_calls == {("describe_resource", "spine", True): 1, ("list_resources", "model", True): 1,
                            ("get_pod_logs", "model", False): 1, ("list_resources", "model", False): 1}


def test_trace_of_a_run_that_never_called_the_model():
    t = trace({"stop": "halted", "wall_s": 0.4, "report": {}})
    assert (t.model_s, t.model_calls, t.cost_usd, t.other_s) == (0.0, 0, None, 0.4)


def _v(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def test_worker_metrics_observe_a_result():
    before = (_v("agent_investigations_total", {"stop": "report"}), _v("agent_tokens_total", {"direction": "input"}),
              _v("agent_tool_calls_total", {"tool": "list_resources", "by": "model", "ok": "false"}),
              _v("agent_investigation_cost_usd_count"))
    trace_metrics.observe(RESULT)
    after = (_v("agent_investigations_total", {"stop": "report"}), _v("agent_tokens_total", {"direction": "input"}),
             _v("agent_tool_calls_total", {"tool": "list_resources", "by": "model", "ok": "false"}),
             _v("agent_investigation_cost_usd_count"))
    assert [a - b for a, b in zip(after, before, strict=True)] == [1, 1000, 1, 1]
