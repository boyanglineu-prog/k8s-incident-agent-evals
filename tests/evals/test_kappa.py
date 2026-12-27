import pytest

from evals.kappa import cohen_kappa


def test_known_values():
    # textbook example: 20 yes/yes, 5 yes/no, 10 no/yes, 15 no/no -> kappa = 0.4
    pairs = [("y", "y")] * 20 + [("y", "n")] * 5 + [("n", "y")] * 10 + [("n", "n")] * 15
    assert cohen_kappa(pairs) == pytest.approx(0.4)
    assert cohen_kappa([("p", "p"), ("f", "f"), ("u", "u")]) == 1.0
    assert cohen_kappa([("p", "f"), ("f", "p")]) == pytest.approx(-1.0)


def test_agreement_by_chance_scores_zero():
    # always saying "pass" against a 50/50 reference agrees half the time: no skill
    assert cohen_kappa([("p", "p"), ("p", "f")] * 10) == pytest.approx(0.0)
