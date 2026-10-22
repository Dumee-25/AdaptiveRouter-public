from decimal import Decimal

import pytest

from adaptive_router import (
    CapabilityProfile,
    LatencyPrior,
    OutputTokenStats,
    RateCard,
    TokenEstimate,
    TokenStat,
    cost_usd,
    estimate_input_tokens,
    estimate_output_tokens,
    predicted_latency_ms,
    reservation_output_bound,
)
from adaptive_router.policies import OutputTokenEstimate

POLICY = OutputTokenEstimate(
    source="rolling_average",
    min_samples=50,
    default_output_tokens=300,
    max_output_tokens_bound=1024,
)


def estimate(
    stats: OutputTokenStats, alias: str = "fast", max_tokens: int | None = None
) -> TokenEstimate:
    return estimate_output_tokens(policy=POLICY, stats=stats, alias=alias, max_tokens=max_tokens)


# --- input tokens ------------------------------------------------------------


@pytest.mark.parametrize(
    ("chars", "tokens"), [(0, 1), (1, 1), (4, 1), (5, 2), (400, 100), (4001, 1001)]
)
def test_input_tokens_are_a_labelled_heuristic(chars: int, tokens: int) -> None:
    result = estimate_input_tokens(chars)

    assert result.tokens == tokens
    assert "heuristic" in result.source


# --- the output-token rule (SPEC.md 7.4) -------------------------------------


def test_with_no_observations_the_policy_default_is_used() -> None:
    result = estimate(OutputTokenStats())

    assert (result.tokens, result.source) == (300, "policy_default")


def test_a_deployment_average_wins_once_it_has_enough_samples() -> None:
    stats = OutputTokenStats(
        by_deployment={"fast": TokenStat(sample_count=50, average=120.4)},
        task_class=TokenStat(sample_count=500, average=200.0),
    )

    result = estimate(stats)

    assert (result.tokens, result.source) == (120, "deployment_rolling_average")


def test_too_few_deployment_samples_fall_back_to_the_task_class_average() -> None:
    stats = OutputTokenStats(
        by_deployment={"fast": TokenStat(sample_count=49, average=120.0)},
        task_class=TokenStat(sample_count=50, average=210.6),
    )

    result = estimate(stats)

    assert (result.tokens, result.source) == (211, "task_class_rolling_average")


def test_too_few_samples_anywhere_fall_back_to_the_default() -> None:
    stats = OutputTokenStats(
        by_deployment={"fast": TokenStat(sample_count=10, average=120.0)},
        task_class=TokenStat(sample_count=10, average=210.0),
    )

    assert estimate(stats).source == "policy_default"


def test_another_deployments_samples_are_not_borrowed() -> None:
    stats = OutputTokenStats(by_deployment={"premium": TokenStat(sample_count=500, average=900.0)})

    assert estimate(stats, alias="fast").source == "policy_default"


def test_the_estimate_is_capped_by_max_tokens_and_says_so() -> None:
    result = estimate(OutputTokenStats(), max_tokens=100)

    assert result.tokens == 100
    assert result.source == "policy_default+capped_by_max_tokens"


def test_a_max_tokens_above_the_estimate_does_not_raise_it() -> None:
    result = estimate(OutputTokenStats(), max_tokens=900)

    assert (result.tokens, result.source) == (300, "policy_default")


def test_the_estimate_is_at_least_one_token() -> None:
    stats = OutputTokenStats(by_deployment={"fast": TokenStat(sample_count=99, average=0.2)})

    assert estimate(stats).tokens == 1


# --- the reservation upper bound ----------------------------------------------


def bound(max_tokens: int | None, limit: int | None) -> TokenEstimate:
    return reservation_output_bound(
        policy=POLICY,
        capabilities=CapabilityProfile(chat=True, max_output_tokens=limit),
        max_tokens=max_tokens,
    )


def test_the_bound_is_max_tokens_when_the_client_sent_one() -> None:
    result = bound(max_tokens=64, limit=4096)

    assert (result.tokens, result.source) == (64, "request_max_tokens")


def test_without_max_tokens_the_bound_is_the_policy_bound() -> None:
    result = bound(max_tokens=None, limit=None)

    assert (result.tokens, result.source) == (1024, "policy_max_output_tokens_bound")


def test_without_max_tokens_a_smaller_deployment_limit_wins() -> None:
    result = bound(max_tokens=None, limit=256)

    assert (result.tokens, result.source) == (256, "deployment_max_output_tokens")


def test_the_bound_never_depends_on_observed_averages() -> None:
    # The scoring estimate moves with observations; the reservation does not.
    assert bound(max_tokens=None, limit=None).tokens == 1024


# --- money and latency ---------------------------------------------------------


def rate(inp: str, out: str, currency: str = "USD") -> RateCard:
    return RateCard(currency, Decimal(inp), Decimal(out), "admin_declared", verified=False)


def test_cost_is_exact_decimal_arithmetic() -> None:
    # 100 * 0.50 + 300 * 1.50 = 500 per million tokens
    assert cost_usd(rate("0.50", "1.50"), input_tokens=100, output_tokens=300) == Decimal(
        "0.00050000"
    )


def test_cost_has_no_float_drift() -> None:
    value = cost_usd(rate("0.10", "0.20"), input_tokens=3, output_tokens=3)

    assert value == Decimal("0.00000090")
    assert isinstance(value, Decimal)


def test_a_zero_rate_card_costs_zero() -> None:
    assert cost_usd(rate("0", "0"), input_tokens=10_000, output_tokens=10_000) == Decimal("0E-8")


PRIOR = LatencyPrior(ttfb_ms=120, ms_per_output_token=Decimal("8.5"), source="x", verified=False)


def test_predicted_duration_is_ttfb_plus_decode_time() -> None:
    assert predicted_latency_ms(PRIOR, output_tokens=100, metric="duration") == 120 + 850


def test_predicted_ttfb_ignores_output_length() -> None:
    assert predicted_latency_ms(PRIOR, output_tokens=10_000, metric="ttfb") == 120


def test_fractional_milliseconds_round_up() -> None:
    assert predicted_latency_ms(PRIOR, output_tokens=3, metric="duration") == 120 + 26
