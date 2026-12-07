"""Proportions with exact one-sided 95% Clopper-Pearson bounds.

Pure stdlib, so the bound is reproducible without SciPy. The binomial tail is
summed in log space and inverted by bisection, which is exact to well below the
reporting precision for any n this programme will see.

A metric with ``n == 0`` has no estimate. It is reported as such and never as
zero or one hundred percent.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

ALPHA = 0.05


def _log_pmf(k: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 0.0 if k == 0 else -math.inf
    if p >= 1.0:
        return 0.0 if k == n else -math.inf
    return (
        math.lgamma(n + 1)
        - math.lgamma(k + 1)
        - math.lgamma(n - k + 1)
        + k * math.log(p)
        + (n - k) * math.log1p(-p)
    )


def _cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p)."""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    terms = [_log_pmf(i, n, p) for i in range(k + 1)]
    top = max(terms)
    if top == -math.inf:
        return 0.0
    return min(1.0, math.exp(top) * sum(math.exp(t - top) for t in terms))


def lower_bound(successes: int, n: int, alpha: float = ALPHA) -> float:
    """One-sided exact lower bound on the success probability.

    The smallest p with P(X >= successes | p) >= alpha, which is
    ``1 - cdf(successes - 1)``. Zero successes give 0.
    """
    _check(successes, n)
    if successes == 0:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if 1.0 - _cdf(successes - 1, n, mid) < alpha:
            lo = mid
        else:
            hi = mid
    return hi


def upper_bound(successes: int, n: int, alpha: float = ALPHA) -> float:
    """One-sided exact upper bound on the success probability."""
    _check(successes, n)
    if successes == n:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if _cdf(successes, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return lo


def _check(successes: int, n: int) -> None:
    if n < 0 or successes < 0 or successes > n:
        raise ValueError(f"invalid proportion {successes}/{n}")


@dataclass(frozen=True)
class Proportion:
    """``successes`` out of ``n``, with an exact one-sided 95% lower bound."""

    successes: int
    n: int

    @property
    def point(self) -> float | None:
        return self.successes / self.n if self.n else None

    @property
    def lower95(self) -> float | None:
        return lower_bound(self.successes, self.n) if self.n else None

    @property
    def errors(self) -> int:
        return self.n - self.successes

    def as_json(self) -> dict[str, object]:
        return {
            "successes": self.successes,
            "n": self.n,
            "errors": self.errors,
            "point": None if self.point is None else round(self.point, 6),
            "lower_bound_95_one_sided": None if self.lower95 is None else round(self.lower95, 6),
        }
