"""Stage 4: retries, the circuit breaker, and the run caps.

Every test runs the same situation under the baseline (Limits()) where it
matters, to show the baseline stays naive.
"""

import json

import pytest

from agent.errors import ErrorKind, ToolError, permanent, transient
from agent.llm import LLMError, ScriptedLLM, Usage, assistant, call
from agent.loop import Limits, run_investigation
from agent.report import SUBMIT_REPORT
from agent.resilience import BreakerLLM, CircuitBreaker, CircuitOpen, Retrier
from agent.tools.base import Tool, ToolRegistry
from agent.tools.describe_resource import DescribeArgs
from agent.tools.get_pod_logs import LogsArgs
from agent.tools.list_events import EventsArgs
from agent.tools.list_recent_deploys import DeploysArgs
from agent.tools.prometheus_query import PromArgs
from tests.agent.test_spine import CRASHING, Picker

ALERT = {"labels": {"alertname": "KubePodCrashLooping", "namespace": "inference", "pod": "web-2", "container": "web"}}
DEPLOYS = {"namespace": "inference", "deployment": "web"}  # not the spine's own list_recent_deploys call


class Clock:
    """Fake monotonic clock; sleep() advances it."""

    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class Flaky(Tool):
    """Fails with the given errors in order, then answers."""

    description = "stub"

    def __init__(self, name, args_cls, errors=()):
        self.name, self.Args, self.errors, self.calls = name, args_cls, list(errors), 0

    def run(self, args):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return f"{self.name} ok"


def registry(**errors):
    specs = [("describe_resource", DescribeArgs), ("list_events", EventsArgs), ("get_pod_logs", LogsArgs),
             ("prometheus_query", PromArgs), ("list_recent_deploys", DeploysArgs)]
    tools = {n: Flaky(n, a, errors.get(n, ())) for n, a in specs}
    return ToolRegistry(list(tools.values()), namespaces=["inference"]), tools


USAGE = Usage(1000, 100)


def run(turns, limits, reg=None, usage=USAGE):
    clock = Clock()
    reg = reg or registry()[0]
    llm = ScriptedLLM(list(turns), usage_per_turn=usage)
    result = run_investigation(ALERT, registry=reg, picker=Picker([CRASHING]), llm=llm, limits=limits,
                               clock=clock, sleep=clock.sleep)
    return result, llm, clock


def done(*ids):
    return assistant(call(SUBMIT_REPORT, {"status": "root_cause_found", "summary": "the pod is OOM-killed",
                                          "hypotheses": [{"cause": "memory limit too low", "confidence": 0.9, "evidence": list(ids)}]}))


# ---------------- Retrier ----------------

def test_retrier_retries_transient_then_succeeds_within_backoff_bounds():
    clock = Clock()
    r = Retrier(tool_retries=3, budget=10, base_s=1, max_s=8, sleep=clock.sleep, clock=clock)
    errors = [transient("503"), transient("503")]

    def fn():
        if errors:
            raise errors.pop(0)
        return "ok"

    assert r.tool(fn) == ("ok", 3) and r.used == 2
    assert 0.5 <= clock.slept[0] <= 1 and 1 <= clock.slept[1] <= 2  # base * 2^n, jitter 50-100%


@pytest.mark.parametrize("err", [permanent("no such pod"), ToolError(ErrorKind.REQUIRES_HUMAN, "403")])
def test_retrier_never_retries_permanent_or_requires_human(err):
    r = Retrier(tool_retries=5, budget=10, sleep=lambda s: pytest.fail("slept"))
    with pytest.raises(ToolError) as e:
        r.tool(lambda: (_ for _ in ()).throw(err))
    assert e.value.tries == 1 and r.used == 0


def test_retrier_stops_at_the_run_budget_and_at_long_retry_after():
    r = Retrier(tool_retries=5, budget=2, sleep=lambda s: None)
    with pytest.raises(ToolError) as e:
        r.tool(lambda: (_ for _ in ()).throw(transient("timeout")))
    assert e.value.tries == 3 and r.used == 2  # budget, not tool_retries, stopped it

    r = Retrier(tool_retries=5, budget=10, max_s=8, sleep=lambda s: pytest.fail("waited out Retry-After"))
    with pytest.raises(ToolError):
        r.tool(lambda: (_ for _ in ()).throw(transient("429", retry_after=60)))


def test_retrier_does_not_sleep_past_the_deadline():
    clock = Clock()
    r = Retrier(tool_retries=5, budget=10, base_s=4, deadline=clock() + 1, sleep=clock.sleep, clock=clock)
    with pytest.raises(ToolError):
        r.tool(lambda: (_ for _ in ()).throw(transient("timeout")))
    assert clock.slept == []


# ---------------- circuit breaker ----------------

class Down:
    model = "down"

    def __init__(self, error):
        self.error, self.calls = error, 0

    def complete(self, messages, tools, *, max_tokens):
        self.calls += 1
        if self.error:
            raise self.error
        return ScriptedLLM([assistant()]).complete(messages, tools, max_tokens=max_tokens)


def test_breaker_opens_fails_fast_then_half_opens():
    clock = Clock()
    breaker = CircuitBreaker(threshold=3, cooldown_s=60, clock=clock)
    api = Down(LLMError(ErrorKind.TRANSIENT, "503"))
    llm = BreakerLLM(api, breaker)
    for _ in range(3):
        with pytest.raises(LLMError):
            llm.complete([], [], max_tokens=10)
    assert breaker.state == "open"
    with pytest.raises(CircuitOpen):
        llm.complete([], [], max_tokens=10)
    assert api.calls == 3  # fast fail: the API was not called

    clock.t += 61
    assert breaker.state == "half_open"
    with pytest.raises(LLMError):  # the trial call fails: open again
        llm.complete([], [], max_tokens=10)
    assert breaker.state == "open" and api.calls == 4

    clock.t += 61
    api.error = None
    llm.complete([], [], max_tokens=10)  # trial succeeds: closed
    assert breaker.state == "closed"


def test_breaker_ignores_non_transient_model_errors():
    breaker = CircuitBreaker(threshold=1)
    llm = BreakerLLM(Down(LLMError(ErrorKind.PERMANENT, "400 bad request")), breaker)
    with pytest.raises(LLMError):
        llm.complete([], [], max_tokens=10)
    assert breaker.state == "closed"


# ---------------- the loop under each policy ----------------

def test_transient_tool_failure_recovered_only_by_robust():
    errors = {"describe_resource": [transient("apiserver timeout"), transient("apiserver timeout")]}
    base, _, _ = run([done("E1")], Limits(), reg=registry(**errors)[0])
    assert base.evidence.get("E1").error_kind is ErrorKind.TRANSIENT

    robust, _, clock = run([done("E1")], Limits.robust(), reg=registry(**errors)[0])
    e1 = robust.evidence.get("E1")
    assert e1.ok and e1.attempts == 3 and robust.retries == 2 and len(clock.slept) == 2
    assert robust.to_dict()["evidence"][0]["attempts"] == 3


def test_permanent_tool_error_is_not_retried_even_when_robust():
    reg, tools = registry(describe_resource=[permanent("pods \"web-2\" not found")])
    result, _, _ = run([done("E1")], Limits.robust(), reg=reg)
    assert tools["describe_resource"].calls == 1 and result.retries == 0


def test_transient_model_failure_retried_only_by_robust():
    turns = [LLMError(ErrorKind.TRANSIENT, "429 rate limited"), done("E1")]
    base, _, _ = run(list(turns), Limits())
    assert base.stop == "llm_error"
    robust, _, _ = run(list(turns), Limits.robust())
    assert robust.stop == "report" and robust.retries == 1


def test_repeated_identical_call_answered_from_earlier_evidence():
    reg, tools = registry()
    turns = [assistant(call("list_recent_deploys", DEPLOYS)), assistant(call("list_recent_deploys", DEPLOYS)),
             assistant(call("describe_resource", {"kind": "Pod", "name": "web-2", "namespace": "inference"})),
             done("E8")]
    result, llm, _ = run(turns, Limits.robust(), reg=reg)
    assert result.stop == "report" and tools["list_recent_deploys"].calls == 2  # the spine's, then the model's once
    assert tools["describe_resource"].calls == 1  # the spine's describe was reused too
    assert result.duplicate_calls == 2
    reply = json.loads([m for m in llm.received[2] if m.role == "tool"][-1].content)
    assert reply["status"] == "duplicate" and reply["evidence_id"] == "E8"

    base, _, _ = run(list(turns), Limits(), reg=registry()[0])
    assert base.duplicate_calls == 0 and len(base.model_calls) == 3


def test_tool_call_cap_refuses_further_calls_and_asks_for_a_report():
    turns = [assistant(call("list_recent_deploys", DEPLOYS)),
             assistant(call("prometheus_query", {"query": "up"})), done("E8")]
    result, llm, _ = run(turns, Limits.robust(max_tool_calls=1))
    assert result.stop == "report" and result.refused_calls == 1 and len(result.model_calls) == 1
    refused = json.loads([m for m in llm.received[2] if m.role == "tool"][-1].content)
    assert refused["status"] == "refused" and "submit_report" in refused["problems"][0]


@pytest.mark.parametrize("limits,cap", [
    (Limits.robust(max_total_tokens=2500), "token"),
    (Limits.robust(max_cost_usd=0.01, usd_per_mtok_in=3.0, usd_per_mtok_out=15.0), "cost"),
])
def test_token_and_cost_caps_end_with_a_partial_report(limits, cap):
    turns = [assistant(call("prometheus_query", {"query": f"up{{n=\"{i}\"}}"})) for i in range(10)]
    result, _, _ = run(turns, limits, usage=Usage(1000, 100) if cap == "token" else Usage(2000, 200))
    assert result.stop == "budget_exhausted" and result.cap == cap
    assert result.report.status == "budget_exhausted" and "evidence gathered: E1" in result.report.summary
    assert result.to_dict()["budget"]["cap"] == cap


def test_wall_time_cap_uses_the_run_deadline():
    class Slow(ScriptedLLM):
        def complete(self, messages, tools, *, max_tokens):
            clock.t += 400
            return super().complete(messages, tools, max_tokens=max_tokens)

    clock = Clock()
    llm = Slow([assistant(call("prometheus_query", {"query": f"up{{n=\"{i}\"}}"})) for i in range(5)])
    result = run_investigation(ALERT, registry=registry()[0], picker=Picker([CRASHING]), llm=llm,
                               limits=Limits.robust(max_wall_s=600), clock=clock, sleep=clock.sleep)
    assert result.cap == "wall time" and len(result.steps) == 2


def test_cost_is_reported_when_prices_are_known():
    result, _, _ = run([done("E1")], Limits(usd_per_mtok_in=3.0, usd_per_mtok_out=15.0))
    assert result.to_dict()["cost_usd"] == pytest.approx((1000 * 3 + 100 * 15) / 1e6)
    assert run([done("E1")], Limits())[0].to_dict()["cost_usd"] is None


def test_paced_llm_spaces_calls_and_daily_quota_stops(tmp_path):
    from agent.resilience import DailyQuota, PacedLLM, QuotaExhausted

    clock = Clock()
    llm = PacedLLM(ScriptedLLM([done("E1")] * 5), min_interval_s=4, quota=DailyQuota(tmp_path / "q.json", "key1", 3),
                   sleep=clock.sleep, clock=clock)
    for _ in range(3):
        llm.complete([], [], max_tokens=10)
    assert clock.slept == [4, 4]  # first call immediate, then spaced
    with pytest.raises(QuotaExhausted):
        llm.complete([], [], max_tokens=10)
    # a second process sees the same count
    with pytest.raises(QuotaExhausted):
        DailyQuota(tmp_path / "q.json", "key1", 3).take()
    assert DailyQuota(tmp_path / "q.json", "key2", 3).take() == 1  # per key
