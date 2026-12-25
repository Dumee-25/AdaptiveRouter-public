"""The intervals, against published examples and their own defining properties."""

import math
import random

import pytest

from adaptive_router.statistics import (
    Interval,
    PairedCounts,
    independent_difference,
    mcnemar_exact,
    median,
    median_interval,
    paired_difference,
    samples_to_reach,
    wilson_interval,
)


def test_wilson_matches_the_published_example() -> None:
    # Newcombe 1998, 81 of 263: 0.2553 to 0.3662.
    interval = wilson_interval(81 / 263, 263)

    assert interval.lower == pytest.approx(0.2553, abs=1e-4)
    assert interval.upper == pytest.approx(0.3662, abs=1e-4)


def test_a_perfect_small_sample_is_not_certainty() -> None:
    interval = wilson_interval(1.0, 20)

    assert interval.upper == 1.0
    assert interval.lower == pytest.approx(0.8389, abs=1e-4)


def test_no_samples_is_the_whole_range() -> None:
    assert wilson_interval(0.9, 0) == Interval(0.0, 1.0)


def test_more_samples_narrow_the_interval() -> None:
    widths = [
        wilson_interval(0.9, n).upper - wilson_interval(0.9, n).lower for n in (10, 100, 1000)
    ]

    assert widths == sorted(widths, reverse=True)


@pytest.mark.parametrize("rate", [0.5, 0.8, 0.9, 0.95, 0.99])
def test_samples_to_reach_is_the_smallest_that_does(rate: float) -> None:
    needed = samples_to_reach(rate)

    assert needed is not None
    assert wilson_interval(1.0, needed).lower >= rate
    assert needed == 1 or wilson_interval(1.0, needed - 1).lower < rate


def test_a_bar_of_one_is_out_of_reach() -> None:
    assert samples_to_reach(1.0) is None
    assert samples_to_reach(0.0) == 1


def test_the_independent_difference_matches_the_published_example() -> None:
    # Newcombe 1998: 56 of 70 against 48 of 80, difference 0.2, 0.0524 to 0.3339.
    result = independent_difference(48, 80, 56, 70)

    assert result is not None
    assert result.difference == pytest.approx(0.2)
    assert result.interval.lower == pytest.approx(0.0524, abs=1e-4)
    assert result.interval.upper == pytest.approx(0.3339, abs=1e-4)
    assert result.excludes_zero


def test_the_difference_is_antisymmetric() -> None:
    forward = independent_difference(48, 80, 56, 70)
    back = independent_difference(56, 70, 48, 80)

    assert forward is not None
    assert back is not None
    assert forward.interval.lower == pytest.approx(-back.interval.upper)


def test_a_group_without_samples_has_no_difference() -> None:
    assert independent_difference(0, 0, 5, 10) is None
    assert paired_difference(PairedCounts(0, 0, 0, 0)) is None


def test_pairs_that_never_disagree_still_leave_uncertainty() -> None:
    result = paired_difference(PairedCounts(both=20, only_first=0, only_second=0, neither=0))

    assert result is not None
    assert result.difference == 0
    assert result.interval.lower < 0 < result.interval.upper
    assert not result.excludes_zero


def test_the_paired_difference_is_second_minus_first() -> None:
    better = paired_difference(PairedCounts(both=40, only_first=0, only_second=15, neither=5))

    assert better is not None
    assert better.difference == pytest.approx(0.25)
    assert better.interval.lower > 0
    assert better.excludes_zero


def test_pairing_is_tighter_than_treating_the_same_cases_as_strangers() -> None:
    paired = paired_difference(PairedCounts(both=60, only_first=2, only_second=12, neither=26))
    apart = independent_difference(62, 100, 72, 100)

    assert paired is not None
    assert apart is not None
    assert paired.difference == pytest.approx(apart.difference)
    width = paired.interval.upper - paired.interval.lower
    assert width < apart.interval.upper - apart.interval.lower


def test_paired_intervals_cover_the_true_difference_about_as_often_as_they_say() -> None:
    draw = random.Random(8)
    covered = 0
    trials = 1500
    for _ in range(trials):
        cells = [0, 0, 0, 0]
        for _ in range(60):
            first = draw.random() < 0.75
            second = draw.random() < (0.95 if first else 0.55)
            cells[(0 if second else 1) if first else (2 if second else 3)] += 1
        result = paired_difference(PairedCounts(*cells))
        assert result is not None
        truth = (0.75 * 0.95 + 0.25 * 0.55) - 0.75
        covered += result.interval.contains(truth)

    assert 0.93 <= covered / trials <= 0.985


def test_mcnemar_is_the_exact_coin_test() -> None:
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(0, 15) == pytest.approx(2 / 2**15)
    assert mcnemar_exact(3, 9) == mcnemar_exact(9, 3)
    assert mcnemar_exact(5, 5) == 1.0
    assert math.isfinite(mcnemar_exact(900, 1100))  # no overflow for large counts


def test_the_median_interval_is_made_of_order_statistics() -> None:
    values = [float(v) for v in range(1, 11)]

    assert median(values) == 5.5
    assert median_interval(values) == Interval(2.0, 9.0)  # 97.9% for n = 10
    assert median_interval(values[:6]) == Interval(1.0, 6.0)
    assert median_interval(values[:5]) is None
    assert median([]) is None
    assert median_interval([]) is None


def test_one_wild_value_does_not_move_the_median_interval() -> None:
    calm = [float(v) for v in range(20)]
    wild = [*calm[:-1], 1e9]

    assert median_interval(calm) == median_interval(wild)
