"""The regression gate: what counts as worse."""

from evals.gate import Metric, compare, load, save


def test_worse_in_the_bad_direction_is_a_regression():
    base = {"rate": Metric(0.9, "higher"), "errors": Metric(0, "lower")}
    assert compare({"rate": Metric(0.95, "higher"), "errors": Metric(0, "lower")}, base) == []
    regs = compare({"rate": Metric(0.85, "higher"), "errors": Metric(2, "lower")}, base)
    assert [(r.name, r.was, r.now) for r in regs] == [("errors", 0, 2), ("rate", 0.9, 0.85)]


def test_tolerance_and_missing_metrics():
    base = {"p": Metric(0.80, "higher", tolerance=0.05), "gone": Metric(1, "higher")}
    regs = compare({"p": Metric(0.76, "higher")}, base)
    assert [str(r) for r in regs] == ["gone: 1 -> missing"]  # 0.76 is within tolerance
    assert compare({"p": Metric(0.74, "higher"), "gone": Metric(1, "higher")}, base)[0].name == "p"


def test_new_metrics_are_not_regressions_and_baseline_round_trips(tmp_path):
    base = {"a": Metric(1, "higher")}
    assert compare({"a": Metric(1, "higher"), "new": Metric(0, "higher")}, base) == []
    save(base, tmp_path / "b.json")
    assert load(tmp_path / "b.json") == base
