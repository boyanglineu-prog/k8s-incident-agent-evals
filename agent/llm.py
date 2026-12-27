"""The model behind the agent, behind one small interface.

    LLMClient.complete(messages, tools) -> Completion

Backends:
- OpenAICompatibleClient: POST {base_url}/chat/completions with function
  calling. Covers llama.cpp and vLLM (self-hosted) and the many hosted APIs
  that speak the same format.
- ScriptedLLM: replays fixed responses; for tests.

The loop never sees a backend's wire format, only these dataclasses. Failures
are typed like tool failures (agent/errors.py), so the loop can treat a
throttled model exactly like a throttled API server.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx

from agent.errors import ToolError, from_http_status, from_network, permanent

Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text, exactly as the model produced it
    # Provider data attached to the call, sent back unchanged (Gemini 3+:
    # {"google": {"thought_signature": ...}}, which it requires in history).
    # None for calls the client made up itself, such as the spine's.
    extra: dict[str, Any] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Message:
    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None  # for role="tool": which call this answers


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)


@dataclass(frozen=True)
class Completion:
    message: Message  # role="assistant"
    usage: Usage
    stop_reason: str  # "tool_calls", "stop", "length", ...
    latency_s: float = 0.0


class LLMError(ToolError):
    """A typed model failure: same kinds as tool errors."""


class LLMClient(Protocol):
    model: str

    def complete(self, messages: Sequence[Message], tools: Sequence[dict[str, Any]], *,
                 max_tokens: int) -> Completion: ...


# ---------------- OpenAI-compatible ----------------

# Gemini 3+ rejects a history whose function calls lack the thought signature
# it issued. For calls it never issued (the spine's, presented as the model's
# own so cluster output stays in the tool-result channel), Google documents
# this placeholder, which skips validation.
GEMINI_PLACEHOLDER_SIGNATURE = "skip_thought_signature_validator"


class OpenAICompatibleClient:
    def __init__(self, base_url: str, model: str, *, api_key: str | None = None,
                 timeout: float = 120.0, transport: httpx.BaseTransport | None = None):
        self.model = model
        self.gemini = "generativelanguage.googleapis.com" in base_url
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout,
                                 transport=transport)

    def complete(self, messages: Sequence[Message], tools: Sequence[dict[str, Any]], *,
                 max_tokens: int) -> Completion:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [_to_wire(m, gemini=self.gemini) for m in messages],
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if tools:
            body["tools"] = [
                {"type": "function",
                 "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                for t in tools
            ]
        start = time.monotonic()
        try:
            resp = self.http.post("/chat/completions", json=body)
        except httpx.TransportError as e:
            raise _llm(from_network(e)) from e
        latency = time.monotonic() - start
        if resp.status_code >= 400:
            retry_after = resp.headers.get("retry-after")
            raise _llm(from_http_status(resp.status_code, resp.text[:500],
                                        retry_after=float(retry_after) if retry_after and retry_after.isdigit() else None))
        try:
            data = resp.json()
            choice = data["choices"][0]
            msg = choice["message"]
        except (ValueError, KeyError, IndexError) as e:
            raise _llm(permanent(f"malformed model response: {resp.text[:300]}")) from e
        calls = tuple(
            ToolCall(id=c.get("id") or f"call_{i}", name=c["function"]["name"],
                     arguments=c["function"].get("arguments") or "{}", extra=c.get("extra_content"))
            for i, c in enumerate(msg.get("tool_calls") or [])
        )
        usage = data.get("usage") or {}
        return Completion(
            message=Message("assistant", msg.get("content") or "", calls),
            usage=Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)),
            stop_reason=choice.get("finish_reason") or "stop",
            latency_s=latency,
        )


def _to_wire(m: Message, *, gemini: bool = False) -> dict[str, Any]:
    if m.role == "tool":
        return {"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content}
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        calls = []
        for i, c in enumerate(m.tool_calls):
            wire: dict[str, Any] = {"id": c.id, "type": "function",
                                    "function": {"name": c.name, "arguments": c.arguments}}
            extra = c.extra
            # Gemini checks the first call of each step; parallel calls carry
            # the signature on the first one only.
            if extra is None and gemini and i == 0:
                extra = {"google": {"thought_signature": GEMINI_PLACEHOLDER_SIGNATURE}}
            if extra is not None:
                wire["extra_content"] = extra
            calls.append(wire)
        out["tool_calls"] = calls
    return out


def _llm(e: ToolError) -> LLMError:
    return LLMError(e.kind, f"model: {e.message}", retry_after=e.retry_after)


# ---------------- scripted (tests) ----------------

@dataclass
class ScriptedLLM:
    """Returns the given assistant turns in order; records what it was sent."""

    turns: list[Message | LLMError]
    model: str = "scripted"
    usage_per_turn: Usage = Usage(1000, 100)
    received: list[list[Message]] = field(default_factory=list)

    def complete(self, messages: Sequence[Message], tools: Sequence[dict[str, Any]], *,
                 max_tokens: int) -> Completion:
        self.received.append(list(messages))
        if not self.turns:
            return Completion(Message("assistant", "(script exhausted)"), self.usage_per_turn, "stop")
        turn = self.turns.pop(0)
        if isinstance(turn, LLMError):
            raise turn
        return Completion(turn, self.usage_per_turn, "tool_calls" if turn.tool_calls else "stop")


def call(name: str, args: dict[str, Any] | str, call_id: str | None = None) -> ToolCall:
    """Test helper: one tool call."""
    raw = args if isinstance(args, str) else json.dumps(args)
    return ToolCall(id=call_id or f"call_{name}_{abs(hash(raw)) % 10_000}", name=name, arguments=raw)


def assistant(*calls: ToolCall, text: str = "") -> Message:
    return Message("assistant", text, tuple(calls))


def tool_names(tools: Iterable[dict[str, Any]]) -> list[str]:
    return [t["name"] for t in tools]


def build_llm(settings) -> OpenAICompatibleClient:
    """The configured model; fails loudly if none is configured."""
    if not settings.llm_base_url or not settings.llm_model:
        raise ValueError("no model configured: set AGENT_LLM_BASE_URL and AGENT_LLM_MODEL "
                         "(and AGENT_LLM_API_KEY for a hosted API)")
    key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
    return OpenAICompatibleClient(settings.llm_base_url, settings.llm_model, api_key=key,
                                  timeout=settings.llm_timeout_s)
