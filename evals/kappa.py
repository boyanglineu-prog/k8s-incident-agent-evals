"""Cohen's kappa: agreement between two raters beyond what chance would give.

kappa = (p_observed - p_expected) / (1 - p_expected), where p_expected is the
agreement two raters with these label frequencies would reach by chance.
1 = perfect, 0 = chance, < 0 = worse than chance. docs/design.md §6 target: >= 0.6.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable


def cohen_kappa(pairs: Iterable[tuple[str, str]]) -> float:
    pairs = list(pairs)
    n = len(pairs)
    if n == 0:
        raise ValueError("no pairs")
    observed = sum(a == b for a, b in pairs) / n
    left, right = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(left[k] * right[k] for k in left) / (n * n)
    if expected == 1.0:  # both raters used a single, identical label
        return 1.0
    return (observed - expected) / (1 - expected)
