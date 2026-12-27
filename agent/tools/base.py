"""The tool contract and the registry that runs every tool call.

One code path for every call, whether it comes from the fixed spine or from
the model:

    raw arguments ─► schema validation ─► tool.run() ─► truncate ─► evidence
                          │                    │
                    invalid: rejected,     ToolError: recorded as
                    not evidence           error evidence (typed)

The registry is stateless between calls; per-run state (the evidence log)
is passed in. The outcome of each call says whether its arguments were valid,
which is what the tool-call validity rate (Stage 1's metric) counts.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from agent.errors import ErrorKind, ToolError
from agent.evidence import CHARS_PER_TOKEN, Evidence, EvidenceLog, Keep, truncate
from agent.tools.fields import NAMESPACES_CONTEXT_KEY

if TYPE_CHECKING:
    from agent.resilience import Retrier

logger = logging.getLogger(__name__)

# Error messages from APIs can embed whole response bodies; cap them too.
MAX_ERROR_CHARS = 2000


class ToolArgs(BaseModel):
    """Base for every tool's arguments: unknown fields are an error, not ignored."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Tool(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    Args: ClassVar[type[ToolArgs]]
    # Output budget for one result, and which end to keep when cutting.
    max_output_tokens: ClassVar[int] = 2000
    keep: ClassVar[Keep] = "head"

    @abstractmethod
    def run(self, args: ToolArgs) -> str:
        """Do the read. Return text for the model; raise ToolError on failure.

        Any other exception is a bug in the tool: the registry turns it into a
        PERMANENT error so one bad tool can't crash a run.
        """


@dataclass(frozen=True)
class CallOutcome:
    tool: str
    valid: bool  # arguments passed schema validation
    evidence: Evidence | None  # None when the call was invalid (nothing was read)
    for_model: dict[str, Any]  # the tool result to hand back to the model

    @property
    def error_kind(self) -> ErrorKind | None:
        if not self.valid:
            return ErrorKind.PERMANENT
        return self.evidence.error_kind if self.evidence else None

    @property
    def halt(self) -> bool:
        """REQUIRES_HUMAN: the run must stop and surface this."""
        return self.error_kind is ErrorKind.REQUIRES_HUMAN


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool], *, namespaces: Sequence[str]):
        self._tools = {t.name: t for t in tools}
        self._namespaces = frozenset(namespaces)
        if not self._namespaces:
            raise ValueError("at least one namespace must be allowed")

    @property
    def names(self) -> list[str]:
        return sorted(self._tools)

    @property
    def namespaces(self) -> frozenset[str]:
        return self._namespaces

    def specs(self) -> list[dict[str, Any]]:
        """Tool definitions for the model: name, description, JSON schema."""
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": self._schema(t.Args),
            }
            for t in self._tools.values()
        ]

    def _schema(self, args: type[ToolArgs]) -> dict[str, Any]:
        schema = args.model_json_schema()
        ns = schema.get("properties", {}).get("namespace")
        if ns is not None:
            # An optional namespace is {"anyOf": [{string}, {null}]}: the enum
            # goes on the string branch, so null stays allowed.
            branches = [b for b in ns.get("anyOf", [ns]) if b.get("type") == "string"]
            for branch in branches:
                branch["enum"] = sorted(self._namespaces)
        return schema

    def validate(
        self, name: str, raw_args: Mapping[str, Any] | str
    ) -> ToolArgs | list[str]:
        """Parse and check a call without running it: the args, or the problems."""
        tool = self._tools.get(name)
        if tool is None:
            return [f"unknown tool {name!r}; available: {self.names}"]
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError as e:
                return [f"arguments are not valid JSON: {e}"]
        if not isinstance(raw_args, Mapping):
            return ["arguments must be a JSON object"]
        try:
            return tool.Args.model_validate(
                raw_args, context={NAMESPACES_CONTEXT_KEY: self._namespaces}
            )
        except ValidationError as e:
            return _describe(e)

    def call(
        self,
        name: str,
        raw_args: Mapping[str, Any] | str,
        evidence_log: EvidenceLog,
        retry: Retrier | None = None,
    ) -> CallOutcome:
        """Validate and run one call. With a Retrier, TRANSIENT errors are
        retried before anything is recorded: the evidence is the final result."""
        args = self.validate(name, raw_args)
        if isinstance(args, list):
            return self._invalid(name, args)
        tool = self._tools[name]

        tries = 1
        try:
            if retry is None:
                text = tool.run(args)
            else:
                text, tries = retry.tool(lambda: tool.run(args))
        except ToolError as e:
            evidence = evidence_log.add(
                tool=name,
                args=args.model_dump(),
                ok=False,
                content=truncate(e.message, MAX_ERROR_CHARS)[0],
                error_kind=e.kind,
                attempts=getattr(e, "tries", 1),
            )
        except Exception as e:  # a bug in the tool, not a cluster fact
            logger.exception("tool %s crashed", name)
            evidence = evidence_log.add(
                tool=name,
                args=args.model_dump(),
                ok=False,
                content=f"internal error in tool {name}: {type(e).__name__}",
                error_kind=ErrorKind.PERMANENT,
            )
        else:
            content, cut = truncate(
                text, tool.max_output_tokens * CHARS_PER_TOKEN, keep=tool.keep
            )
            evidence = evidence_log.add(
                tool=name,
                args=args.model_dump(),
                ok=True,
                content=content,
                truncated=cut,
                attempts=tries,
            )
        return CallOutcome(
            tool=name, valid=True, evidence=evidence, for_model=evidence.for_model()
        )

    @staticmethod
    def _invalid(name: str, problems: list[str]) -> CallOutcome:
        return CallOutcome(
            tool=name,
            valid=False,
            evidence=None,
            for_model={
                "status": "invalid_arguments",
                "error_kind": str(ErrorKind.PERMANENT),
                "problems": problems,
            },
        )


def _describe(e: ValidationError) -> list[str]:
    """Short, model-readable validation problems (no input echo, no doc URLs)."""
    out = []
    for err in e.errors(include_url=False, include_input=False):
        where = ".".join(str(p) for p in err["loc"]) or "(arguments)"
        out.append(f"{where}: {err['msg']}")
    return out
