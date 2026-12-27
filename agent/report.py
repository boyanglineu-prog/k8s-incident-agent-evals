"""The investigation report: what the agent concludes, and on what evidence.

The model submits it by calling the `submit_report` tool; its arguments are
validated twice:
1. the schema (ranked hypotheses, confidences, evidence ID format);
2. every cited evidence ID must exist in this run's EvidenceLog.
A report failing either is sent back to the model with the problems, never
accepted. That is what makes "never assert anything unchecked" enforceable.

Statuses the model may report: root_cause_found, no_fault_found (the benign
cases: something alerted, nothing needs fixing), inconclusive. Two more are
set only by code: halted (a REQUIRES_HUMAN error) and budget_exhausted.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agent.evidence import EvidenceLog

ModelStatus = Literal["root_cause_found", "no_fault_found", "inconclusive"]
Status = Literal["root_cause_found", "no_fault_found", "inconclusive", "halted", "budget_exhausted"]
_ID = re.compile(r"^E[1-9][0-9]*$")

SUBMIT_REPORT = "submit_report"


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cause: str = Field(min_length=10, max_length=600, description="the root cause, specific: which object, which setting, which value")
    confidence: float = Field(ge=0, le=1)
    evidence: list[str] = Field(min_length=1, max_length=10,
                                description="IDs (E1, E2...) of the tool results that support this cause")

    @model_validator(mode="after")
    def _ids(self) -> Hypothesis:
        for e in self.evidence:
            if not _ID.match(e):
                raise ValueError(f"evidence ids look like E1, E2...: {e!r}")
        return self


class ReportArgs(BaseModel):
    """What the model submits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ModelStatus
    summary: str = Field(min_length=10, max_length=1200)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=5,
                                         description="most likely first; may be empty only for no_fault_found / inconclusive")

    @model_validator(mode="after")
    def _consistent(self) -> ReportArgs:
        if self.status == "root_cause_found" and not self.hypotheses:
            raise ValueError("root_cause_found needs at least one hypothesis")
        confidences = [h.confidence for h in self.hypotheses]
        if confidences != sorted(confidences, reverse=True):
            raise ValueError("hypotheses must be ranked: highest confidence first")
        return self


class Report(BaseModel):
    """The final report, as stored: the submitted fields plus how the run ended."""

    model_config = ConfigDict(frozen=True)

    status: Status
    summary: str
    hypotheses: list[Hypothesis] = []


def report_tool_spec() -> dict[str, Any]:
    return {
        "name": SUBMIT_REPORT,
        "description": (
            "Finish the investigation. Call exactly once, when you are done. Every hypothesis "
            "must cite the evidence IDs (E1, E2...) of tool results that support it; IDs that "
            "were never returned are rejected. Use no_fault_found when the alert has a benign "
            "explanation and nothing needs fixing; inconclusive when the evidence does not "
            "settle it."
        ),
        "input_schema": ReportArgs.model_json_schema(),
    }


def validate_report(raw: dict[str, Any] | str, evidence: EvidenceLog) -> Report | list[str]:
    """The accepted report, or the problems to send back to the model."""
    try:
        args = (ReportArgs.model_validate_json(raw) if isinstance(raw, str)
                else ReportArgs.model_validate(raw))
    except ValidationError as e:
        return [f"{'.'.join(map(str, err['loc'])) or '(report)'}: {err['msg']}"
                for err in e.errors(include_url=False, include_input=False)]
    unknown = evidence.unknown([e for h in args.hypotheses for e in h.evidence])
    if unknown:
        return [(f"evidence {', '.join(sorted(set(unknown)))} does not exist in this investigation; "
                 f"cite only IDs returned by tools ({', '.join(sorted(evidence.ids(), key=_num)) or 'none yet'})")]
    return Report(status=args.status, summary=args.summary, hypotheses=args.hypotheses)


def _num(eid: str) -> int:
    return int(eid[1:])

