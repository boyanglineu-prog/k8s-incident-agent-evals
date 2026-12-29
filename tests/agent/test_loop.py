"""run_investigation() driven by a scripted model and stub tools (real schemas)."""

import json

from agent.errors import ErrorKind, requires_human
from agent.llm import LLMError, Message, ScriptedLLM, assistant, call
from agent.loop import NUDGE, Limits, run_investigation
from agent.report import SUBMIT_REPORT
from tests.agent.test_spine import CRASHING, Picker, registry

ALERT = {
    "status": "firing",
    "labels": {"alertname": "KubePodCrashLooping", "namespace": "inference", "pod": "web-2", "container": "web"},
    "annotations": {"summary": "Pod is crash looping."},
    "startsAt": "2026-12-26T10:00:00Z",
}


def report(status="root_cause_found", evidence=("E1",), confidence=0.9, cause="memory limit 64Mi below working set"):
    hyps = [] if status != "root_cause_found" else [{"cause": cause, "confidence": confidence, "evidence": list(evidence)}]
    return {"status": status, "summary": "the container is OOM-killed at startup", "hypotheses": hyps}


FIVE_STEPS = Limits(max_steps=5)


def run(turns, reg=None, picker=None, limits=FIVE_STEPS):
    llm = ScriptedLLM(list(turns))
    result = run_investigation(ALERT, registry=reg or registry(), picker=picker or Picker([CRASHING]),
                               llm=llm, limits=limits)
    return result, llm


def test_spine_then_report_citing_spine_evidence():
    result, llm = run([assistant(call(SUBMIT_REPORT, report(evidence=("E1", "E4"))))])
    assert result.stop == "report" and result.report.status == "root_cause_found"
    assert len(result.spine.outcomes) == 7 and result.model_calls == []
    # the spine reached the model as tool calls + tool results, not as prompt text
    sent = llm.received[0]
    assert [m.role for m in sent[:3]] == ["system", "user", "assistant"]
    assert [c.name for c in sent[2].tool_calls][:2] == ["describe_resource", "list_events"]
    assert all(m.role == "tool" for m in sent[3:10])
    assert json.loads(sent[3].content)["evidence_id"] == "E1"
    assert "untrusted_data" not in sent[0].content + sent[1].content


def test_model_tool_calls_get_next_evidence_ids_and_count_validity():
    turns = [
        assistant(call("list_recent_deploys", {"namespace": "inference"}),
                  call("get_pod_logs", {"namespace": "kube-system", "pod": "x"})),  # namespace not allowed
        assistant(call(SUBMIT_REPORT, report(evidence=("E8",)))),
    ]
    result, llm = run(turns)
    assert result.stop == "report"
    assert [o.valid for o in result.model_calls] == [True, False]
    assert result.model_calls[0].evidence.id == "E8"
    tool_msgs = [m for m in llm.received[1] if m.role == "tool"][-2:]
    assert json.loads(tool_msgs[1].content)["status"] == "invalid_arguments"
    # the record keeps a rejected call's arguments (what the model asked for), a valid one's are in its evidence
    calls = result.to_dict()["model_calls"]
    assert "args" not in calls[0]
    assert calls[1]["args"] == {"namespace": "kube-system", "pod": "x"} and calls[1]["problems"]


def test_report_citing_unknown_evidence_is_rejected_then_corrected():
    turns = [
        assistant(call(SUBMIT_REPORT, report(evidence=("E99",)))),
        assistant(call(SUBMIT_REPORT, report(evidence=("E1",)))),
    ]
    result, llm = run(turns)
    assert result.stop == "report"
    assert len(result.report_rejections) == 1 and "E99" in result.report_rejections[0][0]
    rejection = json.loads(llm.received[1][-1].content)
    assert rejection["status"] == "rejected"


def test_unranked_or_empty_reports_are_rejected():
    bad_rank = {"status": "root_cause_found", "summary": "two causes, wrong order",
                "hypotheses": [{"cause": "first cause here", "confidence": 0.2, "evidence": ["E1"]},
                               {"cause": "second cause here", "confidence": 0.8, "evidence": ["E2"]}]}
    empty = {"status": "root_cause_found", "summary": "no hypotheses at all", "hypotheses": []}
    result, _ = run([assistant(call(SUBMIT_REPORT, bad_rank)), assistant(call(SUBMIT_REPORT, empty)),
                     assistant(call(SUBMIT_REPORT, report()))])
    assert result.stop == "report" and len(result.report_rejections) == 2


def test_no_fault_found_needs_no_hypotheses():
    result, _ = run([assistant(call(SUBMIT_REPORT, report(status="no_fault_found")))])
    assert result.report.status == "no_fault_found" and result.report.hypotheses == []


def test_text_only_turn_gets_a_nudge():
    result, llm = run([Message("assistant", "Let me think."), assistant(call(SUBMIT_REPORT, report()))])
    assert result.stop == "report"
    assert llm.received[1][-1] == Message("user", NUDGE)


def test_step_cap_ends_with_budget_exhausted():
    turns = [assistant(call("list_events", {"namespace": "inference"})) for _ in range(10)]
    result, _ = run(turns, limits=Limits(max_steps=3))
    assert result.stop == "budget_exhausted" and result.report.status == "budget_exhausted"
    assert len(result.steps) == 3


def test_requires_human_from_model_call_halts():
    reg = registry(fail_tool="list_recent_deploys", fail=requires_human("HTTP 403: forbidden"))
    result, _ = run([assistant(call("list_recent_deploys", {"namespace": "inference"})),
                     assistant(call(SUBMIT_REPORT, report()))], reg=reg)
    assert result.stop == "halted" and result.report.status == "halted"
    assert "forbidden" in result.report.summary


def test_requires_human_in_spine_halts_before_any_model_call():
    reg = registry(fail_tool="describe_resource", fail=requires_human("HTTP 401: Unauthorized"))
    result, llm = run([assistant(call(SUBMIT_REPORT, report()))], reg=reg)
    assert result.stop == "halted" and llm.received == []


def test_model_api_failure_ends_the_run_typed():
    result, _ = run([LLMError(ErrorKind.TRANSIENT, "model: HTTP 429: slow down")])
    assert result.stop == "llm_error" and "TRANSIENT" in result.report.summary


def test_result_serialises_with_provenance():
    result, _ = run([assistant(call("list_events", {"namespace": "inference"})),
                     assistant(call(SUBMIT_REPORT, report(evidence=("E8",))))])
    d = json.loads(json.dumps(result.to_dict()))
    assert [e["by"] for e in d["evidence"]] == ["spine"] * 7 + ["model"]
    assert d["usage"] == {"input_tokens": 2000, "output_tokens": 200}
    assert d["model_calls"] == [{"tool": "list_events", "valid": True, "evidence_id": "E8", "problems": None}]


def test_result_names_the_agent_version():
    from agent.version import AGENT_VERSION, fingerprint
    result, _ = run([assistant(call(SUBMIT_REPORT, report()))])
    assert result.to_dict()["agent"] == {"version": AGENT_VERSION, "fingerprint": fingerprint()}
