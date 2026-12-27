"""The registry: validation, evidence IDs, truncation, typed errors.

Uses a fake tool, so no cluster is needed.
"""

from typing import Literal

import pytest
from pydantic import Field

from agent.errors import ErrorKind, permanent, requires_human, transient
from agent.evidence import CHARS_PER_TOKEN, EvidenceLog, truncate
from agent.tools.base import Tool, ToolArgs, ToolRegistry
from agent.tools.fields import ContainerName, Duration, K8sName, Namespace


class EchoArgs(ToolArgs):
    namespace: Namespace
    name: K8sName
    container: ContainerName | None = None
    since: Duration = "1h"
    max_lines: int = Field(default=100, ge=1, le=500)
    mode: Literal["ok", "transient", "permanent", "human", "crash", "big"] = "ok"


class EchoTool(Tool):
    name = "echo"
    description = "test tool"
    Args = EchoArgs
    max_output_tokens = 50
    keep = "tail"

    def run(self, args):
        match args.mode:
            case "transient":
                raise transient("timed out")
            case "permanent":
                raise permanent("pod not found")
            case "human":
                raise requires_human("forbidden")
            case "crash":
                raise KeyError("bug")
            case "big":
                return "line\n" * 1000 + "THE END"
        return f"{args.namespace}/{args.name}"


@pytest.fixture
def reg():
    return ToolRegistry([EchoTool()], namespaces=["inference", "monitoring"])


@pytest.fixture
def ev():
    return EvidenceLog()


def test_valid_call_becomes_evidence(reg, ev):
    out = reg.call("echo", {"namespace": "inference", "name": "sentiment-api-0"}, ev)
    assert out.valid and out.error_kind is None and not out.halt
    assert out.for_model == {
        "evidence_id": "E1",
        "status": "ok",
        "truncated": False,
        "untrusted_data": "inference/sentiment-api-0",
    }
    assert ev.ids() == {"E1"}


def test_ids_increase_per_run(reg, ev):
    for _ in range(3):
        reg.call("echo", {"namespace": "inference", "name": "a"}, ev)
    assert [e.id for e in ev] == ["E1", "E2", "E3"]
    assert EvidenceLog().ids() == set()  # a new run starts again at E1


def test_arguments_accepted_as_json_string(reg, ev):
    assert reg.call("echo", '{"namespace": "inference", "name": "a"}', ev).valid


@pytest.mark.parametrize(
    "args",
    [
        {"namespace": "inference"},                                    # missing name
        {"namespace": "inference", "name": "a", "extra": 1},          # unknown field
        {"namespace": "kube-system", "name": "a"},                    # not on allowlist
        {"namespace": "inference", "name": "Bad_Name"},               # not a k8s name
        {"namespace": "inference", "name": "a", "since": "25h"},      # over 24h
        {"namespace": "inference", "name": "a", "since": "1d"},       # unit not allowed
        {"namespace": "inference", "name": "a", "max_lines": 501},    # over cap
        {"namespace": "inference", "name": "a", "max_lines": 0},
        {"namespace": "inference", "name": "a", "mode": "delete"},    # not in enum
        {"namespace": "inference", "name": "a", "container": "x" * 64},
    ],
)
def test_invalid_arguments_are_rejected_without_evidence(reg, ev, args):
    out = reg.call("echo", args, ev)
    assert not out.valid
    assert out.evidence is None and len(ev) == 0
    assert out.error_kind is ErrorKind.PERMANENT
    assert out.for_model["status"] == "invalid_arguments"
    assert out.for_model["problems"]


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "42"])
def test_non_object_arguments_are_invalid(reg, ev, raw):
    assert not reg.call("echo", raw, ev).valid


def test_unknown_tool_is_invalid(reg, ev):
    out = reg.call("kubectl_delete", {}, ev)
    assert not out.valid and "unknown tool" in out.for_model["problems"][0]


@pytest.mark.parametrize(
    "mode,kind",
    [("transient", ErrorKind.TRANSIENT), ("permanent", ErrorKind.PERMANENT),
     ("human", ErrorKind.REQUIRES_HUMAN), ("crash", ErrorKind.PERMANENT)],
)
def test_tool_errors_are_typed_evidence(reg, ev, mode, kind):
    out = reg.call("echo", {"namespace": "inference", "name": "a", "mode": mode}, ev)
    assert out.valid
    assert out.evidence.id == "E1" and not out.evidence.ok
    assert out.error_kind is kind
    assert out.halt is (kind is ErrorKind.REQUIRES_HUMAN)
    assert out.for_model["status"] == "error"
    assert out.for_model["error_kind"] == kind.value


def test_crash_message_does_not_leak_internals(reg, ev):
    out = reg.call("echo", {"namespace": "inference", "name": "a", "mode": "crash"}, ev)
    assert out.for_model["untrusted_data"] == "internal error in tool echo: KeyError"


def test_output_is_truncated_keeping_the_tail(reg, ev):
    out = reg.call("echo", {"namespace": "inference", "name": "a", "mode": "big"}, ev)
    data = out.for_model["untrusted_data"]
    assert out.for_model["truncated"] is True
    assert len(data) <= EchoTool.max_output_tokens * CHARS_PER_TOKEN
    assert data.endswith("THE END") and "omitted" in data


def test_truncate_head_and_short_text():
    assert truncate("short", 100) == ("short", False)
    text, cut = truncate("A" + "x" * 1000, 200)
    assert cut and text.startswith("A") and len(text) <= 200


def test_schema_is_closed_and_lists_namespaces(reg):
    (spec,) = reg.specs()
    schema = spec["input_schema"]
    assert spec["name"] == "echo"
    assert schema["additionalProperties"] is False
    assert schema["properties"]["namespace"]["enum"] == ["inference", "monitoring"]
    assert set(schema["required"]) == {"namespace", "name"}
    assert schema["properties"]["max_lines"]["maximum"] == 500


def test_unknown_cited_ids(reg, ev):
    reg.call("echo", {"namespace": "inference", "name": "a"}, ev)
    assert ev.unknown(["E1", "E7", "E01"]) == ["E7", "E01"]


def test_tail_truncation_keeps_the_header_line():
    text = "logs of inference/web-1, last 500 line(s):\n" + "line\n" * 500 + "CRASH"
    out, cut = truncate(text, 300, keep="tail")
    assert cut and len(out) <= 300
    assert out.startswith("logs of inference/web-1") and out.endswith("CRASH")
