"""Uncertainty for measured rates and differences (SPEC.md sections 7.8, 7.9 and 15.2).

One implementation for the engine, Tenax Lab and the canary guardrails, so an
interval in a decision, a report and a rollback means the same thing. Standard
library only, no randomness: the same counts always give the same interval.

The methods are chosen for the small samples and rates near 0 or 1 that
evaluation sets produce, where "p plus or minus 1.96 standard errors" is wrong
(it calls 20 out of 20 certain):

- one rate: the Wilson score interval;
- the difference of two independent rates (two canary arms): Newcombe's hybrid
  score interval;
- the difference of two paired rates (two policies on the same cases): Newcombe's
  paired interval, with McNemar's exact test;
- the median of paired differences (cost, latency): the sign-test interval, from
  order statistics, which assumes nothing about the distribution.

Every interval is for one look at the data. Looking repeatedly and stopping at
the first interesting result makes false alarms more likely than the level says.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

# One level everywhere, so figures from different places can be compared.
CONFIDENCE_LEVEL = 0.95
# The standard normal quantile for a two-sided interval at that level.
Z = 1.959963984540054
_PLACES = 6


@dataclass(frozen=True, slots=True)
class Interval:
    lower: float
    upper: float

    def contains(self, value: float) -> bool:
        return self.lower <= value <= self.upper

    def overlaps(self, other: "Interval") -> bool:
        return self.lower <= other.upper and other.lower <= self.upper

    def to_dict(self) -> dict[str, float]:
        return {"lower": round(self.lower, _PLACES), "upper": round(self.upper, _PLACES)}


@dataclass(frozen=True, slots=True)
class RateDifference:
    """``second - first`` for two rates, with its interval."""

    difference: float
    interval: Interval

    @property
    def excludes_zero(self) -> bool:
        return self.interval.lower > 0 or self.interval.upper < 0

    def to_dict(self) -> dict[str, Any]:
        return {"difference": round(self.difference, _PLACES), **self.interval.to_dict()}


@dataclass(frozen=True, slots=True)
class PairedCounts:
    """How the same cases fared under two policies."""

    both: int
    only_first: int
    only_second: int
    neither: int

    @property
    def total(self) -> int:
        return self.both + self.only_first + self.only_second + self.neither


def wilson_interval(rate: float, samples: int) -> Interval:
    """The Wilson score interval for ``rate`` observed over ``samples``.

    No samples is no knowledge: the whole range, not an error and not a point.
    """
    if samples <= 0:
        return Interval(0.0, 1.0)
    p = min(1.0, max(0.0, rate))
    z2 = Z * Z
    denominator = 1 + z2 / samples
    centre = (p + z2 / (2 * samples)) / denominator
    half = Z * math.sqrt(p * (1 - p) / samples + z2 / (4 * samples * samples)) / denominator
    # The ends are exactly 0 and 1 there; rounding must not leave them a hair inside.
    lower = 0.0 if p == 0.0 else max(0.0, centre - half)
    upper = 1.0 if p == 1.0 else min(1.0, centre + half)
    return Interval(lower, upper)


def samples_to_reach(rate: float) -> int | None:
    """The fewest samples whose lower bound reaches ``rate`` with every one passed.

    None when no number of samples can (a bar of 1). With every sample passed the
    Wilson lower bound is ``n / (n + z^2)``.
    """
    if rate >= 1.0:
        return None
    if rate <= 0.0:
        return 1
    needed = max(1, math.ceil(Z * Z * rate / (1.0 - rate)))
    while wilson_interval(1.0, needed).lower < rate:  # rounding, at most a step or two
        needed += 1
    return needed


def independent_difference(
    first_successes: int, first_samples: int, second_successes: int, second_samples: int
) -> RateDifference | None:
    """``second - first`` for two separate groups (Newcombe 1998, method 10)."""
    if first_samples <= 0 or second_samples <= 0:
        return None
    p1 = first_successes / first_samples
    p2 = second_successes / second_samples
    one = wilson_interval(p1, first_samples)
    two = wilson_interval(p2, second_samples)
    below = math.hypot(p2 - two.lower, one.upper - p1)
    above = math.hypot(two.upper - p2, p1 - one.lower)
    difference = p2 - p1
    return RateDifference(
        difference, Interval(max(-1.0, difference - below), min(1.0, difference + above))
    )


def paired_difference(counts: PairedCounts) -> RateDifference | None:
    """``second - first`` for two policies on the same cases (Newcombe 1998, paired method 10).

    Unlike a normal approximation it does not collapse to a point when the two
    never disagree: "no difference seen in 20 cases" is not "no difference".
    """
    n = counts.total
    if n <= 0:
        return None
    a, b, c, d = counts.both, counts.only_first, counts.only_second, counts.neither
    p1 = (a + b) / n
    p2 = (a + c) / n
    one = wilson_interval(p1, n)
    two = wilson_interval(p2, n)
    product = (a + b) * (c + d) * (a + c) * (b + d)
    if product == 0:
        phi = 0.0
    else:
        determinant = float(a * d - b * c)
        if determinant > 0:  # Newcombe's continuity correction
            determinant = max(determinant - n / 2, 0.0)
        phi = determinant / math.sqrt(product)

    def spread(x: float, y: float) -> float:
        return math.sqrt(max(0.0, x * x - 2 * phi * x * y + y * y))

    difference = (c - b) / n
    below = spread(p2 - two.lower, one.upper - p1)
    above = spread(two.upper - p2, p1 - one.lower)
    return RateDifference(
        difference, Interval(max(-1.0, difference - below), min(1.0, difference + above))
    )


def mcnemar_exact(only_first: int, only_second: int) -> float:
    """McNemar's exact two-sided p-value: could the disagreements be a fair coin?"""
    disagreements = only_first + only_second
    if disagreements <= 0:
        return 1.0
    tail = sum(math.comb(disagreements, k) for k in range(min(only_first, only_second) + 1))
    return min(1.0, 2 * tail / (1 << disagreements))


def median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def median_interval(values: Sequence[float]) -> Interval | None:
    """The sign-test interval for a median. None below six values: none exists there."""
    n = len(values)
    ordered = sorted(values)
    # The largest k with P(Binomial(n, 1/2) < k) <= alpha / 2, in exact integers.
    limit = (1 - CONFIDENCE_LEVEL) / 2
    total = 1 << n
    cumulative = 0
    rank = 0
    for k in range(n // 2 + 1):
        cumulative += math.comb(n, k)
        if cumulative / total > limit:
            break
        rank = k + 1
    if rank == 0:
        return None
    return Interval(ordered[rank - 1], ordered[n - rank])
