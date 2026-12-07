"""Exact one-sided Clopper-Pearson bounds used by the evaluation (plan §18.2)."""

from __future__ import annotations

import pytest

from translog_quote.evaluation.conversation.metrics import Proportion, lower_bound, upper_bound


@pytest.mark.parametrize("n", [1, 10, 299, 300, 600])
def test_zero_errors_matches_the_closed_form(n: int) -> None:
    # With every unit a success, the exact lower bound is alpha ** (1 / n).
    assert lower_bound(n, n) == pytest.approx(0.05 ** (1 / n), abs=1e-9)


@pytest.mark.parametrize(("n", "upper_error"), [(300, 0.0099), (600, 0.0050)])
def test_plan_table_zero_error_bounds(n: int, upper_error: float) -> None:
    assert 1 - lower_bound(n, n) == pytest.approx(upper_error, abs=5e-5)


def test_minimum_n_for_a_two_percent_bound_with_two_errors_is_313() -> None:
    assert lower_bound(311, 313) >= 0.98
    assert lower_bound(310, 312) < 0.98


def test_minimum_n_for_a_one_percent_bound_with_zero_errors_is_299() -> None:
    assert lower_bound(299, 299) >= 0.99
    assert lower_bound(298, 298) < 0.99


def test_bounds_bracket_the_point_estimate() -> None:
    for successes, n in [(1, 2), (5, 23), (40, 41), (0, 7)]:
        assert lower_bound(successes, n) <= successes / n <= upper_bound(successes, n)


def test_edges() -> None:
    assert lower_bound(0, 5) == 0.0
    assert upper_bound(5, 5) == 1.0
    with pytest.raises(ValueError):
        lower_bound(6, 5)


def test_an_empty_metric_is_not_measured_rather_than_zero_or_perfect() -> None:
    p = Proportion(0, 0)
    assert p.point is None and p.lower95 is None
    assert p.as_json()["point"] is None
