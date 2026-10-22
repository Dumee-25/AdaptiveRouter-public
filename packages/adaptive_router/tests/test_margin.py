"""Decision margin and flip conditions (SPEC.md section 7.7)."""

import pytest

from adaptive_router import Decision, decide
from adaptive_router.policies import Normalization
from adaptive_router.scoring import flip_conditions
from tests.builders import candidate, default_candidates, inputs, make_policy

# The worked example in SPEC.md section 7.7: weights cost 0.35, latency 0.40,
# reliability 0.25; latency reference range 100 to 6660 ms; runner-up's
# contributions 0.34, 0.24, 0.20; score margin 0.06.
SPEC_NORMALIZATION = Normalization.model_validate(
    {
        "type": "fixed_bounds",
        "expected_cost_usd": {"min": 0.0001, "max": 0.05},
        "expected_latency_ms": {"min": 100, "max": 6660},
        "reliability": {"min": 0.5, "max": 1.0},
        "quality": {"min": 0.0, "max": 1.0},
    }
)


def test_the_spec_example_reproduces() -> None:
    weights = {"cost": 0.35, "latency": 0.40, "reliability": 0.25}
    runner_up = {
        "cost": 0.34 / 0.35,
        "latency": 0.24 / 0.40,
        "reliability": 0.20 / 0.25,
    }

    flips = {
        f.objective: f
        for f in flip_conditions(
            margin=0.06,
            runner_up_utilities=runner_up,
            weights=weights,
            normalization=SPEC_NORMALIZATION,
        )
    }

    assert flips["latency"].achievable
    assert flips["latency"].runner_up_needs == {"predicted_latency_ms": 1740}
    assert not flips["cost"].achievable
    assert flips["cost"].reason == "REQUIRED_UTILITY_ABOVE_BOUND"
    assert not flips["reliability"].achievable
    assert flips["reliability"].reason == "REQUIRED_UTILITY_ABOVE_BOUND"


def test_a_zero_weight_objective_cannot_flip_the_result() -> None:
    flips = flip_conditions(
        margin=0.1,
        runner_up_utilities={"cost": 0.5, "latency": 0.5, "reliability": 0.5},
        weights={"cost": 0.5, "latency": 0.0, "reliability": 0.5},
        normalization=SPEC_NORMALIZATION,
    )

    by_objective = {f.objective: f for f in flips}
    assert not by_objective["latency"].achievable
    assert by_objective["latency"].reason == "OBJECTIVE_HAS_ZERO_WEIGHT"


# --- engine decisions: the stored explanation can be checked from its own numbers ----


def weighted_decision() -> Decision:
    return decide(inputs(policy=make_policy(), candidates=default_candidates()))


def test_margin_is_the_gap_between_winner_and_runner_up() -> None:
    decision = weighted_decision()

    assert decision.margin is not None
    winner = decision.candidate(decision.ranking[0])
    runner = decision.candidate(decision.ranking[1])
    assert winner is not None and runner is not None
    assert decision.margin.runner_up == runner.alias
    assert decision.margin.score_margin == pytest.approx((winner.score or 0) - (runner.score or 0))


def test_each_achievable_flip_would_actually_tie_the_winner() -> None:
    decision = weighted_decision()
    winner = decision.candidate(decision.ranking[0])
    runner = decision.candidate(decision.ranking[1])
    assert winner is not None and runner is not None
    assert decision.margin is not None
    policy = make_policy().routing
    normalization = policy.normalization
    weights = policy.objective_weights
    assert normalization is not None and weights is not None
    w = {
        "cost": weights.cost,
        "latency": weights.latency,
        "reliability": weights.reliability,
        "quality": weights.quality,
    }

    checked = 0
    for flip in decision.margin.flip_conditions:
        if not flip.achievable:
            continue
        assert flip.runner_up_needs is not None
        assert runner.utilities is not None and runner.score is not None
        needs = flip.runner_up_needs
        if flip.objective == "latency":
            bounds = normalization.expected_latency_ms
            utility = (bounds.max - float(needs["predicted_latency_ms"])) / (
                bounds.max - bounds.min
            )
        elif flip.objective == "cost":
            bounds = normalization.expected_cost_usd
            utility = (bounds.max - float(needs["estimated_cost_usd"])) / (bounds.max - bounds.min)
        else:
            bounds = getattr(normalization, flip.objective)
            utility = (float(needs[flip.objective]) - bounds.min) / (bounds.max - bounds.min)
        recomputed = runner.score + w[flip.objective] * (utility - runner.utilities[flip.objective])
        # Rounding is in the direction that makes meeting the figure sufficient.
        assert recomputed == pytest.approx(winner.score, abs=1e-4)
        assert recomputed >= (winner.score or 0) - 1e-9
        checked += 1
    assert checked >= 1  # latency is achievable in the default scenario


def test_flips_the_runner_up_cannot_reach_are_marked_unachievable() -> None:
    decision = weighted_decision()

    assert decision.margin is not None
    by_objective = {f.objective: f for f in decision.margin.flip_conditions}
    assert set(by_objective) == {"cost", "latency", "reliability", "quality"}
    unreachable = [f for f in by_objective.values() if not f.achievable]
    assert unreachable
    for flip in unreachable:
        assert flip.reason == "REQUIRED_UTILITY_ABOVE_BOUND"
        assert flip.runner_up_needs is None


def test_no_margin_with_a_single_eligible_candidate() -> None:
    decision = decide(
        inputs(
            policy=make_policy(routing={"allowed_model_aliases": ["fast"]}),
            candidates={"fast": candidate("fast")},
        )
    )

    assert decision.selected == "fast"
    assert decision.margin is None


def test_a_disabled_quality_objective_has_no_flip_condition() -> None:
    decision = decide(
        inputs(
            policy=make_policy(routing={"missing_quality": "disable_weight"}),
        )
    )

    assert decision.quality_weight_disabled
    assert decision.margin is not None
    assert "quality" not in {f.objective for f in decision.margin.flip_conditions}


def test_the_margin_serializes_into_the_explanation() -> None:
    payload = weighted_decision().to_dict()

    margin = payload["margin"]
    assert margin["runner_up_deployment"] == payload["ranking"][1]
    assert isinstance(margin["score_margin"], float)
    objectives = [f["objective"] for f in margin["flip_conditions"]]
    assert objectives == ["cost", "latency", "reliability", "quality"]
