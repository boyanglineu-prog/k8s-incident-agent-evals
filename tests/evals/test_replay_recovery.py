"""Replay of recorded spine runs, and the Stage 4 recovery measurement."""

import pytest

from agent.errors import ErrorKind
from agent.loop import Limits
from agent.resilience import Retrier
from evals import recovery
from evals.recovery import measure
from evals.replay import fidelity, load_recordings

RECORDINGS = load_recordings()
pytestmark = pytest.mark.skipif(not RECORDINGS, reason="no recorded fault runs")


def test_replay_reproduces_every_recording():
    assert fidelity(RECORDINGS) == []


def test_no_injected_failures_means_everything_is_recovered():
    for limits in (Limits(), Limits.robust()):
        m = measure(RECORDINGS, limits, rate=0.0)
        assert m.recovered == m.expected and m.runs_full == m.runs and m.retries == 0


def test_robust_recovers_more_than_baseline_and_never_retries_permanent():
    base, robust = measure(RECORDINGS, Limits()), measure(RECORDINGS, Limits.robust())
    assert robust.evidence_rate > base.evidence_rate and base.retries == 0
    assert robust.permanent_retried == 0
    assert measure(RECORDINGS, Limits.robust()).recovered == robust.recovered  # deterministic


def test_a_retrier_that_retries_permanent_errors_is_caught(monkeypatch):
    class RetriesEverything(Retrier):
        def _delay(self, e, tries, retries):
            if e.kind is ErrorKind.PERMANENT and tries <= retries:
                return 0.0
            return super()._delay(e, tries, retries)

    def broken(limits):
        return RetriesEverything(tool_retries=limits.tool_retries, budget=limits.retry_budget, sleep=lambda s: None)

    monkeypatch.setattr(recovery, "_retrier", broken)
    m = measure(RECORDINGS, Limits.robust(), rate=0.0)
    assert m.permanent_seen > 0 and m.permanent_retried == m.permanent_seen
