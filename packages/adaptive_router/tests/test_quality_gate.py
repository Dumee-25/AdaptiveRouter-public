"""The quality gate and the missing-quality treatments (SPEC.md sections 7.6 and 7.8)."""

from datetime import timedelta
from typing import Any

import pytest

from adaptive_router import Candidate, Decision, QualityResult, decide
from tests.builders import (
    NOW,
    candidate,
    default_candidates,
    evaluation_set,
    gate,
    inputs,
    make_policy,
    quality_result,
    request,
)

SETS = {"classify-set": evaluation_set(version=3)}


def run(
    results: tuple[QualityResult, ...],
    *,
    task_class: str = "classify",
    sets: Any = SETS,
    candidates: dict[str, Candidate] | None = None,
    gate_overrides: dict[str, Any] | None = None,
    gated: bool = True,
    **policy_overrides: Any,
) -> Decision:
    constraints = {"quality_gates": [gate(**(gate_overrides or {}))] if gated else []}
    policy = make_policy(constraints=constraints, **policy_overrides)
    return decide(
        inputs(
            policy=policy,
            candidates=candidates,
            request_=request(task_class=task_class),
            evaluation_sets=sets,
            quality_results=results,
        )
    )


def reasons(decision: Decision, alias: str) -> tuple[str, ...]:
    evaluation = decision.candidate(alias)
    assert evaluation is not None
    return evaluation.reasons


ALL_PASS = (
    quality_result("economy", rate="0.96"),
    quality_result("fast", rate="0.97"),
    quality_result("premium", rate="0.99"),
)


def test_every_alias_with_a_current_passing_result_is_eligible() -> None:
    decision = run(ALL_PASS)

    assert decision.ranking and set(decision.ranking) == {"economy", "fast", "premium"}


def test_a_failing_pass_rate_makes_a_candidate_ineligible_even_if_it_would_win() -> None:
    results = (
        quality_result("economy", rate="0.90"),  # below the 0.95 bar
        quality_result("fast", rate="0.97"),
        quality_result("premium", rate="0.99"),
    )
    ungated = decide(inputs(request_=request(task_class="classify")))

    decision = run(results, routing={"strategy": "lowest_estimated_cost"})

    assert ungated.selected is not None
    assert reasons(decision, "economy") == ("QUALITY_GATE_FAILED",)
    assert decision.selected == "fast"  # economy is cheapest, but it did not pass


def test_a_pass_rate_exactly_at_the_bar_passes() -> None:
    results = (quality_result("fast", rate="0.95"),)

    decision = run(
        results, candidates={"fast": candidate("fast")}, routing={"allowed_model_aliases": ["fast"]}
    )

    assert decision.selected == "fast"


def test_too_few_samples_cannot_pass() -> None:
    results = (quality_result("fast", rate="0.99", samples=99),)

    decision = run(
        results, candidates={"fast": candidate("fast")}, routing={"allowed_model_aliases": ["fast"]}
    )

    assert reasons(decision, "fast") == ("QUALITY_SAMPLES_TOO_FEW",)


def test_a_missing_result_rejects_by_default() -> None:
    decision = run((quality_result("fast"),))

    assert decision.ranking == ("fast",)
    assert reasons(decision, "economy") == ("QUALITY_EVALUATION_MISSING",)
    assert reasons(decision, "premium") == ("QUALITY_EVALUATION_MISSING",)


def test_a_missing_result_can_warn_instead() -> None:
    decision = run((quality_result("fast"),), gate_overrides={"missing_evaluation": "warn"})

    assert set(decision.ranking) == {"economy", "fast", "premium"}
    economy = decision.candidate("economy")
    assert economy is not None
    assert "QUALITY_EVALUATION_MISSING" in economy.warnings


def test_a_result_for_an_older_set_version_is_stale() -> None:
    stale = quality_result("fast", set_version=2)

    decision = run((stale, quality_result("economy"), quality_result("premium")))

    assert reasons(decision, "fast") == ("QUALITY_EVALUATION_STALE",)


def test_a_result_for_an_older_deployment_version_is_stale() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate("fast", capability_version=2)
    results = (
        quality_result("fast", capability_version=1),
        quality_result("economy"),
        quality_result("premium"),
    )

    decision = run(results, candidates=candidates)

    assert reasons(decision, "fast") == ("QUALITY_EVALUATION_STALE",)


def test_stale_evidence_can_warn_instead_of_rejecting() -> None:
    decision = run(
        (quality_result("fast", set_version=1),),
        gate_overrides={"missing_evaluation": "warn"},
    )

    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.eligible
    assert "QUALITY_EVALUATION_STALE" in fast.warnings


def test_when_the_set_itself_is_unknown_there_is_no_evidence() -> None:
    decision = run(ALL_PASS, sets={})

    assert decision.selected is None
    assert reasons(decision, "fast") == ("QUALITY_EVALUATION_MISSING",)


def test_the_most_recent_current_result_is_used() -> None:
    older = quality_result("fast", rate="0.80", when=NOW - timedelta(days=1))
    newer = quality_result("fast", rate="0.97", when=NOW)

    decision = run(
        (older, newer),
        candidates={"fast": candidate("fast")},
        routing={"allowed_model_aliases": ["fast"]},
    )

    assert decision.selected == "fast"


def test_a_gate_applies_only_to_its_own_task_class() -> None:
    decision = run((), task_class="general")  # no results at all, but no gate for general

    assert set(decision.ranking) == {"economy", "fast", "premium"}


# --- quality as a scored objective -----------------------------------------------------


def test_the_gate_result_feeds_the_quality_utility() -> None:
    decision = run(ALL_PASS)

    premium = decision.candidate("premium")
    assert premium is not None
    assert premium.quality == pytest.approx(0.99)
    assert premium.quality_source == "gate_result"
    assert premium.utilities is not None
    assert premium.utilities["quality"] == pytest.approx(0.99)  # bounds are 0..1


def test_evidence_without_a_gate_still_scores_quality() -> None:
    decision = run(ALL_PASS, gated=False)

    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.quality == pytest.approx(0.97)
    assert fast.quality_source == "evaluation_result"


def test_conservative_prior_scores_missing_quality_as_the_bottom_of_the_range() -> None:
    decision = run((), gated=False, routing={"missing_quality": "conservative_prior"})

    for evaluation in decision.candidates:
        assert evaluation.quality is None
        assert evaluation.quality_source == "conservative_prior"
        assert evaluation.utilities is not None
        assert evaluation.utilities["quality"] == 0.0


def test_evidence_beats_the_conservative_prior() -> None:
    # Same price and speed for both; only the evidence differs.
    twins = {"a": candidate("a"), "b": candidate("b")}
    results = (quality_result("a", rate="0.99"),)

    decision = run(
        results,
        gated=False,
        candidates=twins,
        routing={"allowed_model_aliases": ["a", "b"]},
    )

    assert decision.selected == "a"


def test_disable_weight_drops_quality_for_everyone_and_renormalizes() -> None:
    results = (quality_result("fast", rate="0.99"),)  # one candidate has evidence, two do not

    decision = run(results, gated=False, routing={"missing_quality": "disable_weight"})

    assert decision.quality_weight_disabled
    for evaluation in decision.candidates:
        assert evaluation.contributions is not None
        assert "quality" not in evaluation.contributions
    # 0.35 + 0.30 + 0.25 = 0.90, renormalized to sum to 1 so scores stay on a 0..1 scale.
    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.utilities is not None
    expected = (
        0.35 * fast.utilities["cost"]
        + 0.30 * fast.utilities["latency"]
        + 0.25 * fast.utilities["reliability"]
    ) / 0.90
    assert fast.score == pytest.approx(expected)
    assert decision.to_dict()["quality_weight_disabled"] is True


def test_disable_weight_keeps_quality_when_everyone_has_evidence() -> None:
    decision = run(ALL_PASS, gated=False, routing={"missing_quality": "disable_weight"})

    assert not decision.quality_weight_disabled
    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.contributions is not None
    assert "quality" in fast.contributions


def test_reject_makes_a_candidate_without_evidence_ineligible() -> None:
    results = (quality_result("fast", rate="0.99"),)

    decision = run(results, gated=False, routing={"missing_quality": "reject"})

    assert decision.ranking == ("fast",)
    assert reasons(decision, "economy") == ("QUALITY_EVIDENCE_REQUIRED",)


def test_a_zero_quality_weight_never_asks_for_evidence() -> None:
    weights = {"cost": 0.4, "latency": 0.3, "reliability": 0.3, "quality": 0.0}

    decision = run(
        (), gated=False, routing={"objective_weights": weights, "missing_quality": "reject"}
    )

    assert set(decision.ranking) == {"economy", "fast", "premium"}
    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.contributions is not None
    assert "quality" not in fast.contributions  # a zero weight contributes nothing
    assert decision.margin is not None
    flips = {f.objective: f for f in decision.margin.flip_conditions}
    assert not flips["quality"].achievable
    assert flips["quality"].reason == "OBJECTIVE_HAS_ZERO_WEIGHT"


# --- what the evidence rests on (explanation schema 4) ---------------------------------


def test_a_decision_says_what_each_quality_figure_rests_on() -> None:
    decision = run(ALL_PASS)

    payload = next(c for c in decision.to_dict()["candidates"] if c["deployment"] == "fast")
    quality = payload["quality"]
    assert quality["value"] == 0.97
    assert quality["samples"] == 200
    assert quality["evaluation_set"] == "classify-set"
    assert quality["evaluation_set_version"] == 3
    assert quality["interval"]["confidence"] == 0.95
    assert quality["interval"]["lower"] < 0.97 < quality["interval"]["upper"]
    assert quality["scored"] == 0.97


def test_the_lower_bound_basis_prefers_the_better_supported_rate() -> None:
    twins = {"a": candidate("a"), "b": candidate("b")}
    results = (
        quality_result("a", rate="1.00", samples=8),  # perfect, on almost nothing
        quality_result("b", rate="0.97", samples=1000),
    )
    routing = {"allowed_model_aliases": ["a", "b"]}

    observed = run(results, gated=False, candidates=twins, routing=routing)
    bounded = run(
        results,
        gated=False,
        candidates=twins,
        routing={**routing, "quality_basis": "lower_bound"},
    )

    assert observed.selected == "a"
    assert bounded.selected == "b"
    winner = bounded.candidate("b")
    assert winner is not None
    assert winner.quality == pytest.approx(0.97)  # what was seen is still reported
    assert winner.quality_scored is not None
    assert winner.quality_scored < 0.97


def test_the_margin_says_when_the_evidence_cannot_tell_two_apart() -> None:
    twins = {"a": candidate("a"), "b": candidate("b")}
    routing = {"allowed_model_aliases": ["a", "b"]}
    thin = (quality_result("a", rate="0.95", samples=20), quality_result("b", samples=20))
    thick = (
        quality_result("a", rate="0.80", samples=2000),
        quality_result("b", rate="0.97", samples=2000),
    )

    unclear = run(thin, gated=False, candidates=twins, routing=routing)
    clear = run(thick, gated=False, candidates=twins, routing=routing)
    unknown = run((), gated=False, candidates=twins, routing=routing)

    assert unclear.margin is not None
    assert unclear.margin.quality_intervals_overlap is True
    assert clear.margin is not None
    assert clear.margin.to_dict()["quality_intervals_overlap"] is False
    assert unknown.margin is not None
    assert "quality_intervals_overlap" not in unknown.margin.to_dict()


def test_a_gate_on_the_lower_bound_refuses_a_lucky_small_sample() -> None:
    only = {"fast": candidate("fast")}
    pool = {"allowed_model_aliases": ["fast"]}
    lucky = (quality_result("fast", rate="0.97", samples=100),)
    proven = (quality_result("fast", rate="0.97", samples=1000),)
    strict = {"quality_basis": "lower_bound"}

    assert run(lucky, candidates=only, routing=pool).selected == "fast"
    refused = run(lucky, candidates=only, routing=pool, gate_overrides=strict)
    assert reasons(refused, "fast") == ("QUALITY_LOWER_BOUND_BELOW_GATE",)
    assert run(proven, candidates=only, routing=pool, gate_overrides=strict).selected == "fast"


def test_the_lower_bound_never_admits_what_the_rate_would_not() -> None:
    results = (quality_result("fast", rate="0.90", samples=1000),)

    decision = run(
        results,
        candidates={"fast": candidate("fast")},
        routing={"allowed_model_aliases": ["fast"]},
        gate_overrides={"quality_basis": "lower_bound"},
    )

    assert reasons(decision, "fast") == ("QUALITY_GATE_FAILED",)
