"""The judge with a scripted model: rubric aggregation, budget rules, caching keys."""

import json

import pytest

from agent.llm import Message, ScriptedLLM, assistant, call
from evals.judge import (
    VERDICT_TOOL,
    Case,
    VerdictArgs,
    aggregate,
    case_key,
    case_text,
    judge_run,
    needs_call,
    no_answer,
    store,
)
from faults.spec import load_library

FAULT = load_library().get("image-tag-001")
REQUIRED = FAULT.ground_truth.required_evidence


def run(status="root_cause_found", stop="report", hyps=None):
    hyps = hyps if hyps is not None else [{"cause": "image sentiment-api:v2 does not exist", "confidence": 0.9,
                                           "evidence": ["E1"]}]
    return {"stop": stop, "report": {"status": status, "summary": "the pod cannot pull its image", "hypotheses": hyps},
            "evidence": [{"id": "E1", "tool": "describe_resource", "args": {"kind": "Pod"}, "ok": True,
                          "error_kind": None, "content": "Waiting: ErrImagePull image sentiment-api:v2",
                          "by": "spine"}]}


def verdict(rc="yes", sup="yes", req=("yes", "yes"), claims="yes"):
    return {"root_cause_correct": rc, "supported_by_evidence": sup, "no_unchecked_claims": claims,
            "required_evidence": [{"item": i, "retrieved": r, "evidence_ids": ["E1"]} for i, r in zip(REQUIRED, req, strict=True)],
            "reason": "matches"}


@pytest.mark.parametrize("answers,expected", [
    (verdict(), "pass"),
    (verdict(rc="no"), "fail"),
    (verdict(req=("yes", "unknown")), "unknown"),
    (verdict(claims="no", req=("unknown", "yes")), "fail"),  # any no beats unknown
])
def test_verdict_is_computed_from_the_rubric(answers, expected):
    assert aggregate(VerdictArgs.model_validate(answers), REQUIRED) == expected


def test_judge_call_and_verdict():
    llm = ScriptedLLM([assistant(call(VERDICT_TOOL, verdict()))])
    v = judge_run(FAULT, run(), llm)
    assert v.verdict == "pass" and v.decided_by == "judge" and v.usage["input_tokens"] == 1000
    system, user = llm.received[0]
    assert "GROUND TRUTH" in user.content and "ErrImagePull" in user.content
    assert "ErrImagePull" not in system.content  # cluster output never in the instructions


@pytest.mark.parametrize("r", [run(stop="budget_exhausted", status="budget_exhausted", hyps=[]),
                               run(stop="halted", status="halted", hyps=[]),
                               run(stop="llm_error", status="inconclusive", hyps=[]),
                               run(status="inconclusive", hyps=[])])
def test_runs_without_an_answer_fail_without_a_call(r):
    llm = ScriptedLLM([])
    v = judge_run(FAULT, r, llm)
    assert v.verdict == "fail" and v.decided_by == "code" and llm.received == []


def test_no_fault_found_is_still_graded():
    assert no_answer(run(status="no_fault_found", hyps=[])) is None


def test_judge_that_does_not_answer_is_unknown_with_an_error():
    v = judge_run(FAULT, run(), ScriptedLLM([Message("assistant", "looks right to me")]))
    assert v.verdict == "unknown" and "submit_verdict" in v.error


def test_cache_key_and_reversed_order(tmp_path, monkeypatch):
    two = run(hyps=[{"cause": "image tag v2 missing", "confidence": 0.9, "evidence": ["E1"]},
                    {"cause": "registry down", "confidence": 0.1, "evidence": ["E1"]}])
    assert case_key(FAULT, two, "m") == case_key(FAULT, two, "m")
    assert case_key(FAULT, two, "m") != case_key(FAULT, two, "other-model")
    assert case_key(FAULT, two, "m") != case_key(FAULT, two, "m", reverse=True)
    text = case_text(FAULT, two, reverse=True)
    assert text.index("registry down") < text.index("image tag v2 missing")

    from evals import judge
    monkeypatch.setattr(judge, "JUDGMENTS", tmp_path)
    case = Case(FAULT, "20261227T000000", 1, two)
    assert needs_call(case, "m")
    store(case, judge_run(FAULT, two, ScriptedLLM([assistant(call(VERDICT_TOOL, json.dumps(verdict())))], model="m")))
    assert not needs_call(case, "m")  # graded once, never again
    assert needs_call(case, "other-model")  # a different judge is a different grade


def test_cases_are_grouped_by_agent_version(tmp_path):
    from evals.baseline_run import agent_stats
    from evals.judge import agent_cases, agent_versions

    d = tmp_path / FAULT.id
    d.mkdir()
    def record(stem, version=None):
        inv = {"kind": "agent", "runs": [run(), run()]}
        if version:
            inv["version"] = version
        (d / f"{stem}.json").write_text(json.dumps({"investigation": inv}))
    record("20261201T000000")                # before versioning: v0
    record("20261202T000000", "v0")          # newer v0 record wins
    record("20261203T000000", "v1")
    assert agent_versions([FAULT], tmp_path) == ["v0", "v1"]
    v0 = agent_cases([FAULT], tmp_path, version="v0")
    assert {c.record for c in v0} == {"20261202T000000"} and len(v0) == 2
    assert {c.version for c in agent_cases([FAULT], tmp_path)} == {"v0", "v1"}
    assert agent_stats([FAULT], "v1", only={"other-fault"}).runs == 0


def test_injected_failure_runs_are_a_separate_kind(tmp_path):
    """Stage 4 runs with injected tool failures never count as the version's normal runs."""
    from evals.judge import agent_cases

    d = tmp_path / FAULT.id
    d.mkdir()
    (d / "20261201T000000.json").write_text(json.dumps({"investigation": {"kind": "agent", "version": "v2",
                                                                          "runs": [run()]}}))
    (d / "20261202T000000.json").write_text(json.dumps({"investigation": {
        "kind": "agent_injected", "version": "v2", "injected_rate": 0.3,
        "runs": [{**run(), "policy": "baseline"}, {**run(), "policy": "robust"}]}}))
    normal = agent_cases([FAULT], tmp_path, version="v2")
    injected = agent_cases([FAULT], tmp_path, version="v2", kind="agent_injected")
    assert [c.record for c in normal] == ["20261201T000000"]
    assert [c.run["policy"] for c in injected] == ["baseline", "robust"]


def test_benign_fault_reported_as_a_cause_fails_in_code():
    from evals.judge import decided_in_code

    benign = next(f for f in load_library().faults if f.fault_class == "benign")
    real = next(f for f in load_library().faults if f.fault_class != "benign")
    cause = {"stop": "report", "report": {"status": "root_cause_found", "summary": "s",
                                          "hypotheses": [{"cause": "c", "confidence": 0.9, "evidence": ["E1"]}]}}
    clear = {"stop": "report", "report": {"status": "no_fault_found", "summary": "s", "hypotheses": []}}
    assert "benign" in decided_in_code(benign, cause)
    assert decided_in_code(benign, clear) is None  # still graded by the judge
    assert decided_in_code(real, cause) is None
