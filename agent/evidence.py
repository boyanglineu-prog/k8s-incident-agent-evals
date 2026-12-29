"""Evidence: every tool result the agent sees, numbered E1, E2, ...

A hypothesis in the final report may only cite IDs that exist in this log;
the report validator rejects unknown ones. That is what makes "never assert
anything unchecked" enforceable instead of a hope in the prompt.

Errors are evidence too: "pod payments-7f9 not found" is a fact the agent
retrieved, and a hypothesis may rest on it.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from agent.errors import ErrorKind

# Rough size of one token in characters, for English text and JSON. Used only
# to size the truncation budget; exact token counts come from the model's
# usage report.
CHARS_PER_TOKEN = 4

Keep = Literal["head", "tail"]
MAX_HEADER_CHARS = 200


def truncate(text: str, max_chars: int, *, keep: Keep = "head") -> tuple[str, bool]:
    """Cut text to at most max_chars, saying how much was dropped.

    keep="head" keeps the start (describe output: the important fields come
    first); keep="tail" keeps the end (logs: the crash is at the bottom).
    Returns (text, was_truncated).
    """
    if len(text) <= max_chars:
        return text, False
    marker_room = 64
    body = max(max_chars - marker_room, 0)
    omitted = len(text) - body
    if keep == "tail":
        # Keep a short first line too: tools put their header there ("logs of
        # inference/web-1, last 200 lines"), and without it the model sees
        # lines from it doesn't know where.
        header, sep, _ = text.partition("\n")
        if sep and len(header) <= MAX_HEADER_CHARS and body > len(header) + 1:
            body -= len(header) + 1
            omitted = len(text) - len(header) - 1 - body
            return f"{header}\n[... {omitted} earlier characters omitted ...]\n" + text[len(text) - body :], True
        return f"[... {omitted} earlier characters omitted ...]\n" + text[len(text) - body :], True
    return text[:body] + f"\n[... {omitted} more characters omitted ...]", True


@dataclass(frozen=True)
class Evidence:
    id: str  # "E1", "E2", ...
    tool: str
    args: dict[str, Any]
    ok: bool
    content: str  # tool output (possibly truncated), or the error message
    truncated: bool = False
    error_kind: ErrorKind | None = None
    attempts: int = 1  # >1 when TRANSIENT errors were retried (Stage 4)
    retrieved_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def for_model(self) -> dict[str, Any]:
        """What the model receives as the tool result.

        Output is put in a field named as untrusted data, never mixed into
        instruction text: logs and events can contain text written by
        whoever uses the patient app (docs/design.md §7).
        """
        if self.ok:
            return {
                "evidence_id": self.id,
                "status": "ok",
                "truncated": self.truncated,
                "untrusted_data": self.content,
            }
        return {
            "evidence_id": self.id,
            "status": "error",
            "error_kind": str(self.error_kind),
            "untrusted_data": self.content,
        }


class EvidenceLog:
    """The evidence of one investigation run. IDs are assigned in call order."""

    def __init__(self) -> None:
        self._items: list[Evidence] = []
        self._lock = threading.Lock()

    def add(self, **fields: Any) -> Evidence:
        with self._lock:
            item = Evidence(id=f"E{len(self._items) + 1}", **fields)
            self._items.append(item)
            return item

    def get(self, evidence_id: str) -> Evidence | None:
        with self._lock:
            return next((e for e in self._items if e.id == evidence_id), None)

    def ids(self) -> set[str]:
        with self._lock:
            return {e.id for e in self._items}

    def unknown(self, cited: list[str]) -> list[str]:
        """The cited IDs that don't exist in this run: a report citing any is rejected."""
        known = self.ids()
        return [c for c in cited if c not in known]

    def __iter__(self):
        with self._lock:
            return iter(list(self._items))

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)
