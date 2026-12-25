"""The decision engine: constraints, strategies, ordering and the explanation."""

from decimal import Decimal
from typing import Any

import pytest

from adaptive_router import (
    Candidate,
    CapabilityProfile,
    Decision,
    OutputTokenStats,
    PolicyConfigurationError,
    TokenStat,
    decide,
)
from tests.builders import (
    candidate,
    default_candidates,
    gate,
    inputs,
    make_policy,
    policy_dict,
    request,
)


def run(
    candidates: dict[str, Candidate] | None = None,
    request_kw: dict[str, Any] | None = None,
    **policy_overrides: Any,
) -> Decision:
    return decide(
        inputs(
            policy=make_policy(**policy_overrides),
            candidates=candidates,
            request_=request(**(request_kw or {})),
        )
    )


def reasons(decision: Decision, alias: str) -> tuple[str, ...]:
    evaluation = decision.candidate(alias)
    assert evaluation is not None, alias
    return evaluation.reasons


# --- the baseline weighted decision, checked against hand arithmetic ---------


def test_the_weighted_baseline_matches_hand_computed_scores() -> None:
    # 400 chars -> 100 input tokens; 300 default output tokens. Utilities are
    # against the policy's fixed ranges, so the numbers do not depend on who else is present.
    decision = run()

    assert decision.selected == "fast"
    assert decision.ranking == ("fast", "premium", "economy")
    assert decision.selection_reason == "HIGHEST_ELIGIBLE_WEIGHTED_SCORE"

    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.estimated_cost_usd == Decimal("0.00050000")  # (100*0.5 + 300*1.5) / 1e6
    assert fast.predicted_latency_ms == 120 + 8 * 300
    assert fast.utilities is not None
    assert fast.utilities["cost"] == pytest.approx((0.05 - 0.0005) / (0.05 - 0.0001))
    assert fast.utilities["latency"] == pytest.approx((15000 - 2520) / (15000 - 100))
    assert fast.utilities["reliability"] == pytest.approx((0.97 - 0.5) / 0.5)
    assert fast.utilities["quality"] == 0.0  # no evidence: the conservative prior
    assert fast.quality_source == "conservative_prior"
    expected = 0.35 * fast.utilities["cost"] + 0.30 * fast.utilities["latency"] + 0.25 * 0.94
    assert fast.score == pytest.approx(expected)
    assert decision.selected_score == fast.score

    economy = decision.candidate("economy")
    assert economy is not None
    assert economy.predicted_latency_ms == 900 + 60 * 300  # past the range: utility clamps to 0
    assert economy.utilities is not None
    assert economy.utilities["latency"] == 0.0


def test_contributions_sum_to_the_score() -> None:
    decision = run()

    for evaluation in decision.candidates:
        assert evaluation.contributions is not None
        assert sum(evaluation.contributions.values()) == pytest.approx(evaluation.score or 0.0)


def test_the_same_inputs_give_the_same_decision() -> None:
    first = run().to_dict()
    second = run().to_dict()
    first.pop("evaluation_ms")
    second.pop("evaluation_ms")

    assert first == second


def test_candidate_order_in_the_catalog_does_not_matter() -> None:
    forward = default_candidates()
    backward = dict(reversed(list(forward.items())))

    a, b = run(forward), run(backward)

    assert a.ranking == b.ranking
    assert a.selected == b.selected


# --- hard constraints come first -----------------------------------------------


def test_a_better_scoring_candidate_is_still_removed_by_a_hard_constraint() -> None:
    # "fast" would win on score, but it is not in an allowed region.
    candidates = default_candidates()
    candidates["fast"] = candidate(
        "fast", price=("0.50", "1.50"), latency=(120, "8"), region="us-east"
    )

    decision = run(candidates, constraints={"allowed_regions": ["eu-west"]})

    fast = decision.candidate("fast")
    assert decision.selected == "premium"  # the best of what the constraints leave
    assert reasons(decision, "fast") == ("REGION_NOT_ALLOWED",)
    assert fast is not None
    assert fast.score is None  # never scored


def test_an_unverified_region_is_not_good_enough_for_a_strict_region_rule() -> None:
    candidates = {"fast": candidate("fast", region="eu-west", region_verified=False)}

    decision = run(
        candidates,
        routing={"allowed_model_aliases": ["fast"]},
        constraints={"allowed_regions": ["eu-west"]},
    )

    assert decision.selected is None
    assert reasons(decision, "fast") == ("REGION_UNVERIFIED",)


def test_no_region_rule_means_no_region_check() -> None:
    candidates = {"fast": candidate("fast", region=None, region_verified=False)}

    assert run(candidates, routing={"allowed_model_aliases": ["fast"]}).selected == "fast"


def test_a_deployment_without_a_price_is_rejected() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate("fast", price=None)

    decision = run(candidates)

    assert reasons(decision, "fast") == ("PRICE_UNKNOWN",)
    assert decision.selected != "fast"


def test_only_usd_prices_are_accepted() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate("fast", currency="EUR")

    assert reasons(run(candidates), "fast") == ("PRICE_CURRENCY_UNSUPPORTED",)


def test_a_deployment_without_a_latency_prior_cannot_be_shown_to_meet_the_deadline() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate("fast", latency=None)

    assert reasons(run(candidates), "fast") == ("LATENCY_UNKNOWN",)


def test_the_cost_cap_applies_to_the_reservation_upper_bound() -> None:
    # Expected cost is small, but with no max_tokens the reservation bound is 1024 tokens.
    candidates = {"premium": candidate("premium", price=("5.00", "15.00"))}
    pool = {"routing": {"allowed_model_aliases": ["premium"]}}

    capped = run(candidates, constraints={"max_estimated_request_cost_usd": "0.01"}, **pool)
    roomy = run(candidates, constraints={"max_estimated_request_cost_usd": "0.02"}, **pool)

    assert reasons(capped, "premium") == ("COST_ABOVE_LIMIT",)
    evaluation = capped.candidate("premium")
    assert evaluation is not None
    assert evaluation.estimated_cost_usd is not None
    assert evaluation.estimated_cost_usd < Decimal("0.01")  # the estimate alone would have passed
    assert evaluation.reservation_cost_usd == Decimal("0.01586000")  # (100*5 + 1024*15) / 1e6
    assert roomy.selected == "premium"


def test_max_tokens_lowers_the_reservation_bound_under_the_cap() -> None:
    candidates = {"premium": candidate("premium", price=("5.00", "15.00"))}

    decision = run(
        candidates,
        request_kw={"max_tokens": 100},
        routing={"allowed_model_aliases": ["premium"]},
        constraints={"max_estimated_request_cost_usd": "0.01"},
    )

    assert decision.selected == "premium"


@pytest.mark.parametrize(
    ("capabilities", "request_kw", "expected"),
    [
        (CapabilityProfile(chat=False), {}, "CAPABILITY_CHAT_MISSING"),
        (CapabilityProfile(chat=True), {"needs_streaming": True}, "CAPABILITY_STREAMING_MISSING"),
        (
            CapabilityProfile(chat=True),
            {"roles": frozenset({"system", "user"})},
            "CAPABILITY_SYSTEM_MESSAGES_MISSING",
        ),
        (
            CapabilityProfile(chat=True),
            {"roles": frozenset({"developer"})},
            "CAPABILITY_DEVELOPER_ROLE_MISSING",
        ),
        (
            CapabilityProfile(chat=True, max_output_tokens=100),
            {"max_tokens": 500},
            "MAX_TOKENS_EXCEEDS_LIMIT",
        ),
        (
            CapabilityProfile(chat=True, context_window=50),
            {},
            "CONTEXT_WINDOW_EXCEEDED",
        ),
    ],
)
def test_capability_and_limit_mismatches_are_rejected_before_dispatch(
    capabilities: CapabilityProfile, request_kw: dict[str, Any], expected: str
) -> None:
    candidates = {"fast": candidate("fast", capabilities=capabilities)}

    decision = run(candidates, request_kw=request_kw, routing={"allowed_model_aliases": ["fast"]})

    assert decision.selected is None
    assert expected in reasons(decision, "fast")


def test_streaming_compatibility_can_be_required_by_policy() -> None:
    candidates = {"fast": candidate("fast", capabilities=CapabilityProfile(chat=True))}

    decision = run(
        candidates,
        routing={"allowed_model_aliases": ["fast"]},
        constraints={"require_streaming_compatibility": True},
    )

    assert "CAPABILITY_STREAMING_MISSING" in reasons(decision, "fast")


def test_a_provider_outside_the_allowlist_is_rejected() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate("fast", provider="other")

    decision = run(candidates, constraints={"provider_allowlist": ["mock"]})

    assert reasons(decision, "fast") == ("PROVIDER_NOT_ALLOWED",)


def test_a_disabled_deployment_is_rejected() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate("fast", enabled=False)

    assert reasons(run(candidates), "fast") == ("DEPLOYMENT_DISABLED",)


def test_a_predicted_duration_past_the_deadline_is_rejected() -> None:
    candidates = default_candidates()
    candidates["economy"] = candidate("economy", latency=(900, "200"))  # 900 + 60000 ms

    assert reasons(run(candidates), "economy") == ("DEADLINE_EXCEEDED",)


def test_a_stream_may_outlast_the_deadline_but_not_the_first_byte_timeout() -> None:
    slow_to_start = candidate("fast", latency=(13_000, "1"))
    slow_to_finish = candidate("economy", latency=(100, "500"))

    decision = run(
        {"fast": slow_to_start, "economy": slow_to_finish},
        request_kw={"needs_streaming": True},
        routing={"allowed_model_aliases": ["fast", "economy"]},
    )

    assert "FIRST_BYTE_EXCEEDS_TIMEOUT" in reasons(decision, "fast")
    assert decision.candidate("economy") is not None
    assert decision.candidate("economy").eligible  # type: ignore[union-attr]


def test_every_failing_reason_is_reported_not_just_the_first() -> None:
    candidates = {
        "fast": candidate("fast", price=None, enabled=False, provider="other", region="us-east")
    }

    decision = run(
        candidates,
        routing={"allowed_model_aliases": ["fast"]},
        constraints={"provider_allowlist": ["mock"], "allowed_regions": ["eu-west"]},
    )

    assert set(reasons(decision, "fast")) == {
        "DEPLOYMENT_DISABLED",
        "PROVIDER_NOT_ALLOWED",
        "REGION_NOT_ALLOWED",
        "PRICE_UNKNOWN",
    }


def test_nothing_eligible_is_a_decision_not_an_error() -> None:
    decision = run(constraints={"provider_allowlist": ["nobody"]})

    assert decision.selected is None
    assert decision.selection_reason == "NO_ELIGIBLE_CANDIDATE"
    assert decision.ranking == ()
    assert decision.margin is None
    assert all(not c.eligible for c in decision.candidates)


def test_an_alias_missing_from_the_catalog_is_reported() -> None:
    decision = run(
        {"fast": candidate("fast")},
        routing={"allowed_model_aliases": ["fast", "ghost"]},
    )

    assert decision.selected == "fast"
    assert reasons(decision, "ghost") == ("UNKNOWN_ALIAS",)


# --- strategies ------------------------------------------------------------------


def test_lowest_estimated_cost_picks_the_cheapest_eligible() -> None:
    decision = run(routing={"strategy": "lowest_estimated_cost"})

    assert decision.selected == "economy"
    assert decision.selection_reason == "LOWEST_ESTIMATED_COST"
    assert decision.ranking == ("economy", "fast", "premium")
    assert decision.selected_score is None
    assert decision.margin is not None
    assert decision.margin.runner_up == "fast"
    assert decision.margin.compared == {
        "metric": "estimated_cost_usd",
        "selected": "0.00013000",
        "runner_up": "0.00050000",
    }


def test_lowest_estimated_cost_skips_the_cheapest_if_it_is_ineligible() -> None:
    candidates = default_candidates()
    candidates["economy"] = candidate("economy", price=("0.10", "0.40"), enabled=False)

    assert run(candidates, routing={"strategy": "lowest_estimated_cost"}).selected == "fast"


def test_lowest_predicted_latency_picks_the_fastest() -> None:
    decision = run(routing={"strategy": "lowest_predicted_latency"})

    assert decision.selected == "fast"
    assert decision.selection_reason == "LOWEST_PREDICTED_LATENCY"
    assert decision.margin is not None
    assert decision.margin.compared is not None
    assert decision.margin.compared["metric"] == "predicted_latency_ms"


def test_the_latency_metric_can_be_ttfb_instead_of_duration() -> None:
    # For 300 output tokens "fast" finishes first; "snappy" produces its first byte first.
    candidates = {
        "fast": candidate("fast", latency=(500, "5")),  # 500 + 1500 = 2000 ms
        "snappy": candidate("snappy", latency=(50, "50")),  # 50 + 15000 = 15050 ms
    }
    pool = {"allowed_model_aliases": ["fast", "snappy"], "strategy": "lowest_predicted_latency"}

    by_duration = run(candidates, routing=pool)
    by_ttfb = run(candidates, routing={**pool, "latency_metric": "ttfb"})

    assert by_duration.selected == "fast"
    assert by_ttfb.selected == "snappy"


def test_priority_takes_the_first_eligible_in_order() -> None:
    routing = {"strategy": "priority", "priority_order": ["premium", "fast", "economy"]}

    decision = run(routing=routing)

    assert decision.selected == "premium"
    assert decision.selection_reason == "PRIORITY_ORDER_FIRST_ELIGIBLE"
    assert decision.ranking == ("premium", "fast", "economy")


def test_priority_skips_ineligible_entries() -> None:
    candidates = default_candidates()
    candidates["premium"] = candidate("premium", enabled=False)
    routing = {"strategy": "priority", "priority_order": ["premium", "fast", "economy"]}

    decision = run(candidates, routing=routing)

    assert decision.selected == "fast"
    assert decision.ranking == ("fast", "economy")


def test_priority_only_considers_the_listed_aliases() -> None:
    routing = {"strategy": "priority", "priority_order": ["premium"]}

    decision = run(routing=routing)

    assert [c.alias for c in decision.candidates] == ["premium"]


def test_fixed_uses_its_alias_and_lists_eligible_fallbacks_after_it() -> None:
    routing = {"strategy": "fixed", "fixed_alias": "premium", "fallback_aliases": ["fast"]}

    decision = run(routing=routing)

    assert decision.selected == "premium"
    assert decision.selection_reason == "FIXED_ALIAS"
    assert decision.ranking == ("premium", "fast")  # economy is not on the list


def test_fixed_falls_to_its_fallback_when_the_alias_is_ineligible() -> None:
    candidates = default_candidates()
    candidates["premium"] = candidate("premium", region="us-east")
    routing = {"strategy": "fixed", "fixed_alias": "premium", "fallback_aliases": ["fast"]}

    decision = run(candidates, routing=routing, constraints={"allowed_regions": ["eu-west"]})

    assert decision.selected == "fast"
    assert decision.selection_reason == "FIXED_FALLBACK"


def test_an_explicit_alias_bypasses_the_strategy_but_not_the_constraints() -> None:
    chosen = run(request_kw={"explicit_alias": "premium"})
    refused = run(
        request_kw={"explicit_alias": "premium"},
        constraints={"provider_allowlist": ["nobody"]},
    )

    assert chosen.selected == "premium"
    assert chosen.strategy == "explicit"
    assert chosen.selection_reason == "EXPLICIT_ALIAS"
    assert chosen.margin is None
    assert refused.selected is None
    assert reasons(refused, "premium") == ("PROVIDER_NOT_ALLOWED",)


def test_an_explicit_alias_need_not_be_in_the_routing_pool() -> None:
    candidates = default_candidates()
    candidates["extra"] = candidate("extra")

    decision = run(candidates, request_kw={"explicit_alias": "extra"})

    assert decision.selected == "extra"


def test_an_unknown_explicit_alias_is_ineligible() -> None:
    decision = run(request_kw={"explicit_alias": "ghost"})

    assert decision.selected is None
    assert reasons(decision, "ghost") == ("UNKNOWN_ALIAS",)


# --- tie-breaking is deterministic -----------------------------------------------


def identical(alias: str, **kw: Any) -> Candidate:
    return candidate(alias, price=("1.00", "1.00"), latency=(100, "1"), reliability=0.9, **kw)


def test_equal_scores_break_by_spend_then_latency_then_alias() -> None:
    pool = ["zeta", "alpha", "mid"]
    candidates = {alias: identical(alias) for alias in pool}

    decision = run(candidates, routing={"allowed_model_aliases": pool})

    assert decision.ranking == ("alpha", "mid", "zeta")  # all else equal: stable alias order


def test_a_cheaper_candidate_wins_a_score_tie() -> None:
    # Cost weight zero, so cost cannot move the score; spend must break the tie.
    weights = {"cost": 0.0, "latency": 0.5, "reliability": 0.5, "quality": 0.0}
    pool = ["dear", "cheap"]
    candidates = {
        "dear": candidate("dear", price=("9.00", "9.00"), latency=(100, "1"), reliability=0.9),
        "cheap": candidate("cheap", price=("1.00", "1.00"), latency=(100, "1"), reliability=0.9),
    }

    decision = run(
        candidates,
        routing={"allowed_model_aliases": pool, "objective_weights": weights},
    )

    dear, cheap = decision.candidate("dear"), decision.candidate("cheap")
    assert dear is not None
    assert cheap is not None
    assert dear.score == pytest.approx(cheap.score)
    assert decision.selected == "cheap"


# --- the output-token estimate flows through ----------------------------------------


def test_observed_output_length_changes_the_estimate_and_names_its_source() -> None:
    stats = OutputTokenStats(by_deployment={"fast": TokenStat(sample_count=80, average=50.0)})

    decision = decide(inputs(output_stats=stats))

    fast = decision.candidate("fast")
    assert fast is not None
    assert fast.output_tokens is not None
    assert (fast.output_tokens.tokens, fast.output_tokens.source) == (
        50,
        "deployment_rolling_average",
    )
    assert fast.estimated_cost_usd == Decimal("0.00012500")  # (100*0.5 + 50*1.5) / 1e6
    other = decision.candidate("economy")
    assert other is not None
    assert other.output_tokens is not None
    assert other.output_tokens.source == "policy_default"  # fast's samples are not borrowed


def test_the_reservation_bound_ignores_observations() -> None:
    stats = OutputTokenStats(by_deployment={"fast": TokenStat(sample_count=80, average=50.0)})

    fast = decide(inputs(output_stats=stats)).candidate("fast")

    assert fast is not None
    assert fast.reservation_output_tokens is not None
    assert fast.reservation_output_tokens.tokens == 1024


# --- misuse is loud ---------------------------------------------------------------------


def test_a_weighted_policy_without_weights_is_a_configuration_error() -> None:
    raw = policy_dict()
    del raw["routing"]["objective_weights"]
    from adaptive_router import PolicyDocument

    document = PolicyDocument.model_validate(raw)

    with pytest.raises(PolicyConfigurationError):
        decide(inputs(policy=document))


# --- gates, as used by routing --------------------------------------------------------------


def test_a_gate_for_another_task_class_does_not_apply() -> None:
    decision = run(constraints={"quality_gates": [gate(task_class="classify")]})

    assert decision.selected == "fast"  # general request; no gate in play


def test_the_explanation_serializes_to_plain_json_types() -> None:
    import json

    payload = run().to_dict(policy_version=7)

    text = json.dumps(payload)  # raises on Decimal or other non-JSON types
    assert json.loads(text)["policy"] == {"name": "balanced-support", "version": 7}
    assert payload["schema_version"] == 4
    assert "budget_remaining_usd" not in payload  # no hard budget applied
    assert payload["selected_deployment"] == "fast"


def test_the_explanation_records_the_request_features_and_never_content() -> None:
    decision = run(
        request_kw={
            "input_chars": 1234,
            "roles": frozenset({"user", "system"}),
            "max_tokens": 64,
            "needs_streaming": True,
        }
    )

    assert decision.to_dict()["request"] == {
        "input_chars": 1234,
        "roles": ["system", "user"],
        "max_tokens": 64,
        "streaming": True,
        "explicit_alias": None,
    }


def test_a_named_alias_is_recorded_in_the_request_features() -> None:
    decision = run(request_kw={"explicit_alias": "premium"})

    assert decision.selected == "premium"
    assert decision.to_dict()["request"]["explicit_alias"] == "premium"


# --- Phase 4: circuit state and the remaining hard budget ------------------------------------


def test_an_open_circuit_makes_a_candidate_ineligible() -> None:
    candidates = default_candidates()
    candidates["fast"] = candidate(
        "fast", price=("0.50", "1.50"), latency=(120, "8"), reliability=0.97, circuit_open=True
    )

    decision = run(candidates)

    assert reasons(decision, "fast") == ("CIRCUIT_OPEN",)
    assert decision.selected == "premium"
    assert "fast" not in decision.ranking


def test_a_reservation_above_the_remaining_budget_is_ineligible() -> None:
    # Reservation bounds with 100 input and 1024 output tokens: economy 0.00041960,
    # fast 0.00158600, premium 0.01586000.
    decision = decide(inputs(budget_remaining_usd=Decimal("0.001")))

    assert reasons(decision, "premium") == ("BUDGET_INSUFFICIENT",)
    assert reasons(decision, "fast") == ("BUDGET_INSUFFICIENT",)
    assert decision.selected == "economy"
    assert decision.to_dict()["budget_remaining_usd"] == "0.001"


def test_an_exhausted_budget_leaves_nothing_eligible() -> None:
    decision = decide(inputs(budget_remaining_usd=Decimal("0")))

    assert decision.selected is None
    assert all(c.reasons == ("BUDGET_INSUFFICIENT",) for c in decision.candidates)


def test_a_budget_with_room_changes_nothing() -> None:
    assert decide(inputs(budget_remaining_usd=Decimal("100"))).selected == run().selected
