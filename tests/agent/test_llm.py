"""The OpenAI-compatible client against a mocked HTTP endpoint."""

import json

import httpx
import pytest

from agent.config import AgentSettings
from agent.errors import ErrorKind
from agent.llm import LLMError, Message, OpenAICompatibleClient, ToolCall, build_llm

TOOLS = [{"name": "list_events", "description": "d", "input_schema": {"type": "object", "properties": {}}}]


def client(handler, **kw):
    return OpenAICompatibleClient("http://llm/v1", "test-model", transport=httpx.MockTransport(handler), **kw)


def test_request_shape_and_tool_call_parsing():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                         "tool_calls": [{"id": "c1", "type": "function",
                                         "function": {"name": "list_events", "arguments": '{"namespace":"inference"}'}}]}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 15},
        })

    msgs = [Message("system", "s"), Message("user", "u"),
            Message("assistant", "", (ToolCall("spine_1", "list_events", "{}"),)),
            Message("tool", '{"evidence_id":"E1"}', tool_call_id="spine_1")]
    out = client(handler, api_key="k").complete(msgs, TOOLS, max_tokens=500)

    assert seen["url"] == "http://llm/v1/chat/completions" and seen["auth"] == "Bearer k"
    body = seen["body"]
    assert body["model"] == "test-model" and body["max_tokens"] == 500 and body["temperature"] == 0
    assert body["tools"][0]["function"]["name"] == "list_events"
    assert body["messages"][2]["tool_calls"][0]["id"] == "spine_1"
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "spine_1", "content": '{"evidence_id":"E1"}'}
    assert out.message.tool_calls == (ToolCall("c1", "list_events", '{"namespace":"inference"}'),)
    assert out.usage.input_tokens == 120 and out.usage.output_tokens == 15
    assert out.stop_reason == "tool_calls"


def test_no_api_key_sends_no_auth_header():
    def handler(req):
        assert "authorization" not in req.headers
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    assert client(handler).complete([Message("user", "u")], [], max_tokens=10).message.content == "hi"


@pytest.mark.parametrize("status,kind", [(429, ErrorKind.TRANSIENT), (503, ErrorKind.TRANSIENT),
                                         (400, ErrorKind.PERMANENT), (401, ErrorKind.REQUIRES_HUMAN)])
def test_http_errors_are_typed(status, kind):
    with pytest.raises(LLMError) as e:
        client(lambda req: httpx.Response(status, text="nope")).complete([], [], max_tokens=10)
    assert e.value.kind is kind


def test_network_error_and_malformed_body():
    def refused(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMError) as e:
        client(refused).complete([], [], max_tokens=10)
    assert e.value.kind is ErrorKind.TRANSIENT
    with pytest.raises(LLMError) as e:
        client(lambda req: httpx.Response(200, json={"oops": 1})).complete([], [], max_tokens=10)
    assert e.value.kind is ErrorKind.PERMANENT


def test_build_llm_refuses_to_guess_a_model():
    with pytest.raises(ValueError, match="no model configured"):
        build_llm(AgentSettings())


GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai"
SIG = {"google": {"thought_signature": "sig-from-gemini"}}


def test_provider_extra_on_tool_calls_round_trips_and_spine_calls_get_gemini_placeholder():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [
                {"id": "c1", "type": "function", "extra_content": SIG,
                 "function": {"name": "list_events", "arguments": "{}"}}]}}]})

    llm = OpenAICompatibleClient(GEMINI, "gemini-x", transport=httpx.MockTransport(handler))
    spine = Message("assistant", "", (ToolCall("spine_1", "list_events", "{}"), ToolCall("spine_2", "list_events", "{}")))
    reply = llm.complete([Message("user", "u"), spine], TOOLS, max_tokens=50).message
    assert reply.tool_calls[0].extra == SIG

    llm.complete([Message("user", "u"), spine, reply], TOOLS, max_tokens=50)
    spine_wire, reply_wire = sent[1]["messages"][1], sent[1]["messages"][2]
    # the made-up spine step: placeholder on its first call only (parallel-call rule)
    assert spine_wire["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"
    assert "extra_content" not in spine_wire["tool_calls"][1]
    # the model's own call: its real signature, unchanged
    assert reply_wire["tool_calls"][0]["extra_content"] == SIG


def test_no_placeholder_for_other_providers():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    spine = Message("assistant", "", (ToolCall("spine_1", "list_events", "{}"),))
    client(handler).complete([Message("user", "u"), spine], TOOLS, max_tokens=50)
    assert "extra_content" not in sent[0]["messages"][1]["tool_calls"][0]
