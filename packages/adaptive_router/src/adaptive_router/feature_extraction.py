"""Estimates the router scores and constrains with (SPEC.md sections 7.4 and 7.5).

Output length is the least certain input to a cost estimate, so there are two
separate numbers:

- a **scoring** estimate: a rolling average of what this project's task class,
  and then this deployment, actually produced, once there are enough samples;
- a **reservation** bound: an upper limit that a budget can safely hold back.

Each carries the name of the rule that produced it, so an explanation can say
whether a number is an observation or a default.
"""

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from adaptive_router.policies import LatencyMetric, OutputTokenEstimate
from adaptive_router.types import CapabilityProfile, LatencyPrior, OutputTokenStats, RateCard

CHARS_PER_TOKEN = 4
_MILLION = Decimal(1_000_000)
_EIGHT_PLACES = Decimal("0.00000001")


@dataclass(frozen=True, slots=True)
class TokenEstimate:
    tokens: int
    source: str


def estimate_input_tokens(input_chars: int) -> TokenEstimate:
    """A heuristic: there is no tokenizer here, and providers count differently.

    Treat it as approximate. The source name says so.
    """
    tokens = max(1, math.ceil(max(0, input_chars) / CHARS_PER_TOKEN))
    return TokenEstimate(tokens, "chars_div_4_heuristic")


def estimate_output_tokens(
    *,
    policy: OutputTokenEstimate,
    stats: OutputTokenStats,
    alias: str,
    max_tokens: int | None,
) -> TokenEstimate:
    """The scoring estimate (SPEC.md section 7.4), as a fallback chain.

    1. this deployment's rolling average, once it has ``min_samples``;
    2. the project and task class average, once it has ``min_samples``;
    3. the policy's ``default_output_tokens``.

    Capped at the request's ``max_tokens`` when the client supplied one.
    """
    deployment = stats.by_deployment.get(alias)
    if deployment is not None and deployment.sample_count >= policy.min_samples:
        tokens, source = round(deployment.average), "deployment_rolling_average"
    elif stats.task_class is not None and stats.task_class.sample_count >= policy.min_samples:
        tokens, source = round(stats.task_class.average), "task_class_rolling_average"
    else:
        tokens, source = policy.default_output_tokens, "policy_default"

    tokens = max(1, tokens)
    if max_tokens is not None and tokens > max_tokens:
        tokens, source = max_tokens, f"{source}+capped_by_max_tokens"
    return TokenEstimate(tokens, source)


def reservation_output_bound(
    *, policy: OutputTokenEstimate, capabilities: CapabilityProfile, max_tokens: int | None
) -> TokenEstimate:
    """The upper bound a budget reservation uses (SPEC.md sections 7.4 and 14.2).

    The request's ``max_tokens`` when supplied; otherwise the smaller of the
    policy's bound and the deployment's own maximum.
    """
    if max_tokens is not None:
        return TokenEstimate(max_tokens, "request_max_tokens")
    limit = capabilities.max_output_tokens
    if limit is not None and limit < policy.max_output_tokens_bound:
        return TokenEstimate(limit, "deployment_max_output_tokens")
    return TokenEstimate(policy.max_output_tokens_bound, "policy_max_output_tokens_bound")


def cost_usd(rate: RateCard, *, input_tokens: int, output_tokens: int) -> Decimal:
    """Decimal arithmetic throughout; no floats touch money (SPEC.md section 12.2)."""
    total = Decimal(input_tokens) * rate.input_per_million + Decimal(output_tokens) * (
        rate.output_per_million
    )
    return (total / _MILLION).quantize(_EIGHT_PLACES, rounding=ROUND_HALF_EVEN)


def predicted_latency_ms(prior: LatencyPrior, *, output_tokens: int, metric: LatencyMetric) -> int:
    """Time to first byte, or total duration, from the deployment's declared prior."""
    if metric == "ttfb":
        return prior.ttfb_ms
    return prior.ttfb_ms + math.ceil(prior.ms_per_output_token * output_tokens)
