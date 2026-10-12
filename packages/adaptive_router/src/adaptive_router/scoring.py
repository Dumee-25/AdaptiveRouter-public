"""Scoring and the decision margin (SPEC.md sections 7.6 and 7.7).

Each objective becomes a bounded utility in [0, 1] against the policy's fixed
reference ranges, and the score is a weighted sum. Because the score is linear,
"what would the runner-up need to tie?" has an exact answer: on objective *i*
alone it needs ``score_margin / w_i`` more utility, converted back to the
objective's own unit through the same reference range.
"""

import math
from decimal import ROUND_FLOOR, Decimal

from adaptive_router.explain import FlipCondition, FlipUnavailable
from adaptive_router.policies import Bounds, Normalization, ObjectiveWeights

OBJECTIVES = ("cost", "latency", "reliability", "quality")
# Scores closer than this are treated as equal and broken by spend, then latency.
TIE_PLACES = 9
_EIGHT_PLACES = Decimal("0.00000001")


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def lower_is_better(value: float, bounds: Bounds) -> float:
    """1.0 at ``bounds.min`` or below, 0.0 at ``bounds.max`` or above."""
    return clamp01((bounds.max - value) / (bounds.max - bounds.min))


def higher_is_better(value: float, bounds: Bounds) -> float:
    return clamp01((value - bounds.min) / (bounds.max - bounds.min))


def effective_weights(weights: ObjectiveWeights, *, quality_active: bool) -> dict[str, float]:
    """The weights actually applied.

    When the quality objective is disabled (``missing_quality: disable_weight``
    and evidence is missing) the remaining weights are renormalized to sum to 1,
    so scores stay on the same 0 to 1 scale. If nothing remains, every score is 0
    and the tie-break (spend, then latency) decides.
    """
    chosen = {
        "cost": weights.cost,
        "latency": weights.latency,
        "reliability": weights.reliability,
    }
    if quality_active:
        chosen["quality"] = weights.quality
    total = sum(chosen.values())
    if total <= 0:
        return {name: 0.0 for name in chosen}
    return {name: value / total for name, value in chosen.items()}


def weighted_score(
    utilities: dict[str, float], weights: dict[str, float]
) -> tuple[float, dict[str, float]]:
    contributions = {name: weights[name] * utilities[name] for name in weights}
    return sum(contributions.values()), contributions


def tie_key(score: float) -> float:
    """Negated and rounded, so ascending order is best score first and near-ties compare equal."""
    return -round(score, TIE_PLACES)


def flip_conditions(
    *,
    margin: float,
    runner_up_utilities: dict[str, float],
    weights: dict[str, float],
    normalization: Normalization,
    quality_disabled: bool = False,
) -> tuple[FlipCondition, ...]:
    """One flip condition per objective (SPEC.md section 7.7).

    An objective whose weight is zero cannot flip the result, and says so. The
    quality objective is left out only when it was disabled for this decision
    because evidence was missing (``missing_quality: disable_weight``).
    """
    conditions: list[FlipCondition] = []
    for objective in OBJECTIVES:
        if objective == "quality" and quality_disabled:
            continue
        weight = weights.get(objective, 0.0)
        if weight <= 0:
            conditions.append(
                FlipCondition(
                    objective, achievable=False, reason=FlipUnavailable.OBJECTIVE_HAS_ZERO_WEIGHT
                )
            )
            continue
        needed = runner_up_utilities[objective] + margin / weight
        if needed > 1.0 + 1e-12:
            conditions.append(
                FlipCondition(
                    objective, achievable=False, reason=FlipUnavailable.REQUIRED_UTILITY_ABOVE_BOUND
                )
            )
            continue
        conditions.append(
            FlipCondition(
                objective,
                achievable=True,
                runner_up_needs=_needs(objective, clamp01(needed), normalization),
            )
        )
    return tuple(conditions)


def _needs(objective: str, utility: float, normalization: Normalization) -> dict[str, object]:
    """The objective's own value that produces ``utility``. Rounded so that reaching it flips."""
    if objective == "cost":
        bounds = normalization.expected_cost_usd
        value = Decimal(str(bounds.max - utility * (bounds.max - bounds.min)))
        # Lower cost is better: round down so that meeting the figure is enough.
        return {"estimated_cost_usd": str(value.quantize(_EIGHT_PLACES, rounding=ROUND_FLOOR))}
    if objective == "latency":
        bounds = normalization.expected_latency_ms
        return {
            "predicted_latency_ms": math.floor(bounds.max - utility * (bounds.max - bounds.min))
        }
    bounds = normalization.reliability if objective == "reliability" else normalization.quality
    value_up = bounds.min + utility * (bounds.max - bounds.min)
    # Higher is better: round up so that meeting the figure is enough.
    return {objective: round(math.ceil(value_up * 1_000_000) / 1_000_000, 6)}
