from agent.evidence import EvidenceLog
from evals.run import stage1
from evals.tool_validity import (
    Case,
    Rate,
    offline_registry,
    schema_guard,
    validity_rate,
)


def test_schema_guard_has_no_leaks_or_false_rejects():
    g = schema_guard()
    assert g.leaks == [] and g.false_rejects == []
    assert g.rejected.total >= 30 and g.accepted.total >= 10


def test_schema_guard_reports_a_leak():
    # A "malformed" case that is actually valid must show up as a leak.
    g = schema_guard([Case("extra_field", "list_events", {"namespace": "inference"})])
    assert len(g.leaks) == 1 and g.rejected == Rate(0, 1)


def test_validity_rate_counts_model_calls():
    reg, ev = offline_registry(), EvidenceLog()
    outs = [reg.call("kubectl", {}, ev), reg.call("list_events", {"namespace": "default"}, ev)]
    assert validity_rate(outs) == Rate(0, 2)
    assert str(validity_rate([])) == "n/a (no calls)"


def test_stage1_passes(capsys):
    # stage1 only: stage 2's result depends on live run records, not on code
    metrics = {}
    assert stage1(metrics) is True and metrics["stage1.schema_guard.rejected"].value == 1.0
    assert "malformed calls rejected" in capsys.readouterr().out
