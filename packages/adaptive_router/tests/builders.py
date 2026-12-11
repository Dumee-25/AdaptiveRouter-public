"""Builders for routing fixtures.

The default scenario is three synthetic deployments with different declared
prices and latency priors, so each strategy has a different, predictable winner.
Numbers are priors for testing the engine, not claims about any real model.
"""

import copy
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from adaptive_router import (
    Candidate,
    CapabilityProfile,
    EvaluationSetInfo,
    LatencyPrior,
    OutputTokenStats,
    PolicyDocument,
    QualityResult,
    RateCard,
    RoutingInputs,
    RoutingRequest,
)

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=UTC)

BASE_POLICY: dict[str, Any] = {
    "schema_version": 1,
    "name": "balanced-support",
    "routing": {
        "strategy": "weighted",
        "allowed_model_aliases": ["economy", "fast", "premium"],
        "objective_weights": {"cost": 0.35, "latency": 0.30, "reliability": 0.25, "quality": 0.10},
        "normalization": {
            "type": "fixed_bounds",
            "expected_cost_usd": {"min": 0.0001, "max": 0.05},
            "expected_latency_ms": {"min": 100, "max": 15000},
            "reliability": {"min": 0.5, "max": 1.0},
            "quality": {"min": 0.0, "max": 1.0},
        },
        "missing_quality": "conservative_prior",
        "output_token_estimate": {
            "source": "rolling_average",
            "min_samples": 50,
            "default_output_tokens": 300,
            "max_output_tokens_bound": 1024,
        },
    },
    "constraints": {
        "max_estimated_request_cost_usd": "0.10",
        "deadline_ms": 25000,
        "provider_allowlist": [],
        "allowed_regions": [],
        "quality_gates": [],
    },
    "reliability": {
        "max_total_attempts": 2,
        "retry_transient_statuses": [429, 502, 503, 504],
        "timeout_connect_ms": 3000,
        "timeout_first_byte_ms": 12000,
    },
}


def merge(base: dict[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def policy_dict(**overrides: Any) -> dict[str, Any]:
    return merge(BASE_POLICY, overrides)


def make_policy(**overrides: Any) -> PolicyDocument:
    return PolicyDocument.model_validate(policy_dict(**overrides))


def candidate(
    alias: str,
    *,
    price: tuple[str, str] | None = ("1.00", "2.00"),
    latency: tuple[int, str] | None = (200, "10"),
    reliability: float | None = 0.95,
    provider: str = "mock",
    region: str | None = "eu-west",
    region_verified: bool = True,
    enabled: bool = True,
    capability_version: int = 1,
    capabilities: CapabilityProfile | None = None,
    currency: str = "USD",
    circuit_open: bool = False,
) -> Candidate:
    rate = (
        None
        if price is None
        else RateCard(
            currency=currency,
            input_per_million=Decimal(price[0]),
            output_per_million=Decimal(price[1]),
            source="admin_declared",
            verified=False,
        )
    )
    prior = (
        None
        if latency is None
        else LatencyPrior(
            ttfb_ms=latency[0],
            ms_per_output_token=Decimal(latency[1]),
            source="admin_declared",
            verified=False,
        )
    )
    return Candidate(
        alias=alias,
        provider=provider,
        capabilities=capabilities
        or CapabilityProfile(chat=True, streaming=True, system_messages=True, developer_role=True),
        capability_version=capability_version,
        enabled=enabled,
        region=region,
        region_verified=region_verified,
        rate_card=rate,
        latency=prior,
        reliability=reliability,
        circuit_open=circuit_open,
    )


def default_candidates() -> dict[str, Candidate]:
    return {
        "economy": candidate(
            "economy", price=("0.10", "0.40"), latency=(900, "60"), reliability=0.90
        ),
        "fast": candidate("fast", price=("0.50", "1.50"), latency=(120, "8"), reliability=0.97),
        "premium": candidate(
            "premium", price=("5.00", "15.00"), latency=(700, "25"), reliability=0.995
        ),
    }


def request(**overrides: Any) -> RoutingRequest:
    values: dict[str, Any] = {"task_class": "general", "input_chars": 400, "now": NOW}
    values.update(overrides)
    return RoutingRequest(**values)


def inputs(
    *,
    policy: PolicyDocument | None = None,
    candidates: Mapping[str, Candidate] | None = None,
    request_: RoutingRequest | None = None,
    evaluation_sets: Mapping[str, EvaluationSetInfo] | None = None,
    quality_results: tuple[QualityResult, ...] = (),
    output_stats: OutputTokenStats | None = None,
    budget_remaining_usd: Decimal | None = None,
) -> RoutingInputs:
    return RoutingInputs(
        request=request_ or request(),
        policy=policy or make_policy(),
        candidates=candidates or default_candidates(),
        evaluation_sets=evaluation_sets or {},
        quality_results=quality_results,
        output_stats=output_stats or OutputTokenStats(),
        budget_remaining_usd=budget_remaining_usd,
    )


def evaluation_set(
    name: str = "classify-set", *, version: int = 3, task_class: str = "classify"
) -> EvaluationSetInfo:
    return EvaluationSetInfo(
        name=name, version=version, task_class=task_class, scoring_method="exact_match"
    )


def quality_result(
    alias: str,
    *,
    rate: str = "0.97",
    samples: int = 200,
    set_name: str = "classify-set",
    set_version: int = 3,
    capability_version: int = 1,
    when: datetime = NOW,
) -> QualityResult:
    return QualityResult(
        evaluation_set=set_name,
        evaluation_set_version=set_version,
        deployment_alias=alias,
        capability_version=capability_version,
        sample_count=samples,
        pass_rate=Decimal(rate),
        evaluated_at=when,
    )


def gate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task_class": "classify",
        "evaluation_set": "classify-set",
        "min_pass_rate": "0.95",
        "min_samples": 100,
        "missing_evaluation": "reject",
    }
    return {**base, **overrides}
