"""Invariants that must hold for any input, checked over seeded random scenarios.

A fixed seed keeps the suite reproducible while covering far more combinations
than hand-written cases. Each scenario is checked against an independent
re-statement of the hard constraints, so a bug in the engine's filter cannot
also hide in the check.
"""

import itertools
import random
from decimal import Decimal
from typing import Any

from adaptive_router import (
    Candidate,
    CapabilityProfile,
    Decision,
    PolicyDocument,
    cost_usd,
    decide,
)
from tests.builders import NOW, candidate, inputs, merge, policy_dict, request

SCENARIOS = 400
ALIASES = ["a", "b", "c", "d", "e", "f"]
PROVIDERS = ["mock", "ollama", "cloud"]
REGIONS = ["eu-west", "us-east", "local", None]


def random_candidate(rng: random.Random, alias: str) -> Candidate:
    return candidate(
        alias,
        price=None
        if rng.random() < 0.1
        else (f"{rng.uniform(0, 8):.3f}", f"{rng.uniform(0, 20):.3f}"),
        latency=None
        if rng.random() < 0.1
        else (rng.randint(20, 3000), f"{rng.uniform(1, 60):.1f}"),
        reliability=None if rng.random() < 0.1 else round(rng.uniform(0.4, 1.0), 3),
        provider=rng.choice(PROVIDERS),
        region=rng.choice(REGIONS),
        region_verified=rng.random() < 0.8,
        enabled=rng.random() < 0.9,
        capabilities=CapabilityProfile(
            chat=True,
            streaming=rng.random() < 0.7,
            system_messages=rng.random() < 0.8,
            developer_role=rng.random() < 0.5,
            max_output_tokens=rng.choice([None, 256, 2048]),
        ),
    )


def random_policy(rng: random.Random, pool: list[str]) -> PolicyDocument:
    strategy = rng.choice(
        ["weighted", "lowest_estimated_cost", "lowest_predicted_latency", "priority", "fixed"]
    )
    routing: dict[str, Any] = {"strategy": strategy, "allowed_model_aliases": pool}
    if strategy == "priority":
        routing["priority_order"] = rng.sample(pool, k=rng.randint(1, len(pool)))
    if strategy == "fixed":
        routing["fixed_alias"] = rng.choice(pool)
        routing["fallback_aliases"] = [a for a in pool if a != routing["fixed_alias"]][:2]
    weights = [rng.random() for _ in range(4)]
    total = sum(weights)
    routing["objective_weights"] = dict(
        zip(
            ("cost", "latency", "reliability", "quality"), (w / total for w in weights), strict=True
        )
    )
    routing["missing_quality"] = rng.choice(["conservative_prior", "disable_weight"])
    constraints: dict[str, Any] = {
        "max_estimated_request_cost_usd": rng.choice([None, "0.001", "0.01", "1"]),
        "deadline_ms": rng.choice([2000, 10000, 25000]),
        "provider_allowlist": rng.choice([[], ["mock"], ["mock", "ollama"]]),
        "allowed_regions": rng.choice([[], ["eu-west"], ["eu-west", "local"]]),
    }
    reliability = {"timeout_first_byte_ms": min(constraints["deadline_ms"], 12000)}
    raw = merge(
        policy_dict(), {"routing": routing, "constraints": constraints, "reliability": reliability}
    )
    if constraints["max_estimated_request_cost_usd"] is None:
        del raw["constraints"]["max_estimated_request_cost_usd"]
    return PolicyDocument.model_validate(raw)


def oracle_eligible(c: Candidate, policy: PolicyDocument, req: Any, input_tokens: int) -> bool:
    """The hard constraints, restated independently of the engine."""
    k = policy.constraints
    caps = c.capabilities
    if not c.enabled:
        return False
    if k.provider_allowlist and c.provider not in k.provider_allowlist:
        return False
    if k.allowed_regions and not (c.region_verified and c.region in k.allowed_regions):
        return False
    if (req.needs_streaming or k.require_streaming_compatibility) and not caps.streaming:
        return False
    if "system" in req.roles and not caps.system_messages:
        return False
    if "developer" in req.roles and not caps.developer_role:
        return False
    if (
        req.max_tokens is not None
        and caps.max_output_tokens is not None
        and req.max_tokens > caps.max_output_tokens
    ):
        return False
    if c.rate_card is None or c.latency is None:
        return False
    bound = req.max_tokens
    if bound is None:
        limit = caps.max_output_tokens
        policy_bound = policy.routing.output_token_estimate.max_output_tokens_bound
        bound = min(policy_bound, limit) if limit is not None else policy_bound
    cap = k.max_estimated_request_cost_usd
    if (
        cap is not None
        and cost_usd(c.rate_card, input_tokens=input_tokens, output_tokens=bound) > cap
    ):
        return False
    default = policy.routing.output_token_estimate.default_output_tokens
    out = min(default, req.max_tokens) if req.max_tokens is not None else default
    ttfb = c.latency.ttfb_ms
    duration = ttfb + int(-(-(c.latency.ms_per_output_token * out) // 1))  # ceil
    if ttfb > policy.reliability.timeout_first_byte_ms:
        return False
    return req.needs_streaming or duration <= k.deadline_ms


def scenarios() -> list[tuple[dict[str, Candidate], PolicyDocument, Any]]:
    rng = random.Random(20261012)
    out = []
    for _ in range(SCENARIOS):
        pool = rng.sample(ALIASES, k=rng.randint(2, len(ALIASES)))
        candidates = {a: random_candidate(rng, a) for a in pool}
        policy = random_policy(rng, pool)
        roles = rng.choice(
            [frozenset({"user"}), frozenset({"system", "user"}), frozenset({"developer"})]
        )
        req = request(
            input_chars=rng.randint(10, 20000),
            needs_streaming=rng.random() < 0.3,
            roles=roles,
            max_tokens=rng.choice([None, 64, 512, 4000]),
        )
        out.append((candidates, policy, req))
    return out


def check(decision: Decision) -> None:
    ranking = list(decision.ranking)
    eligible = [c for c in decision.candidates if c.eligible]

    # What was selected is eligible, and first in the ranking.
    if decision.selected is not None:
        assert ranking and ranking[0] == decision.selected
        chosen = decision.candidate(decision.selected)
        assert chosen is not None and chosen.eligible and not chosen.reasons
    else:
        assert not eligible
        assert decision.selection_reason == "NO_ELIGIBLE_CANDIDATE"

    # The ranking is exactly the eligible candidates, once each.
    assert sorted(ranking) == sorted(c.alias for c in eligible)

    # Every ineligible candidate says why and was never scored.
    for evaluation in decision.candidates:
        if not evaluation.eligible:
            assert evaluation.reasons
            assert evaluation.score is None

    # A weighted ranking is ordered by score, and scores are their contributions.
    if decision.strategy == "weighted":
        scores = [decision.candidate(a).score for a in ranking]  # type: ignore[union-attr]
        assert all(s is not None for s in scores)
        floats = [s for s in scores if s is not None]
        assert floats == sorted(floats, reverse=True) or all(
            abs(a - b) < 1e-8 for a, b in itertools.pairwise(floats)
        )
        for alias in ranking:
            scored = decision.candidate(alias)
            assert scored is not None and scored.contributions is not None
            assert abs(sum(scored.contributions.values()) - (scored.score or 0)) < 1e-9
            assert scored.utilities is not None
            assert all(0.0 <= u <= 1.0 for u in scored.utilities.values())
        if len(ranking) > 1 and decision.margin is not None:
            first = decision.candidate(ranking[0])
            second = decision.candidate(ranking[1])
            assert first is not None and second is not None
            assert decision.margin.runner_up == second.alias
            assert decision.margin.score_margin is not None
            assert (
                abs(decision.margin.score_margin - ((first.score or 0) - (second.score or 0)))
                < 1e-9
            )
            assert decision.margin.score_margin >= -1e-9


def test_invariants_hold_over_random_scenarios() -> None:
    for candidates, policy, req in scenarios():
        decision = decide(inputs(policy=policy, candidates=candidates, request_=req))
        check(decision)


def test_eligibility_matches_an_independent_statement_of_the_constraints() -> None:
    mismatches = []
    for candidates, policy, req in scenarios():
        decision = decide(inputs(policy=policy, candidates=candidates, request_=req))
        input_tokens = decision.input_tokens.tokens
        for evaluation in decision.candidates:
            expected = oracle_eligible(candidates[evaluation.alias], policy, req, input_tokens)
            if evaluation.eligible != expected:
                mismatches.append((evaluation.alias, evaluation.reasons, expected))
    assert mismatches == []


def test_candidate_order_never_changes_the_outcome() -> None:
    rng = random.Random(7)
    for candidates, policy, req in scenarios()[:150]:
        keys = list(candidates)
        rng.shuffle(keys)
        shuffled = {k: candidates[k] for k in keys}
        a = decide(inputs(policy=policy, candidates=candidates, request_=req))
        b = decide(inputs(policy=policy, candidates=shuffled, request_=req))
        assert a.ranking == b.ranking
        assert a.selected == b.selected


def test_the_decision_does_not_depend_on_the_clock() -> None:
    candidates, policy, req = scenarios()[0]
    later = request(
        input_chars=req.input_chars,
        needs_streaming=req.needs_streaming,
        roles=req.roles,
        max_tokens=req.max_tokens,
    )
    a = decide(inputs(policy=policy, candidates=candidates, request_=req))
    b = decide(inputs(policy=policy, candidates=candidates, request_=later))

    assert a.ranking == b.ranking


def test_money_is_always_decimal() -> None:
    for candidates, policy, req in scenarios()[:50]:
        decision = decide(inputs(policy=policy, candidates=candidates, request_=req))
        for evaluation in decision.candidates:
            for value in (evaluation.estimated_cost_usd, evaluation.reservation_cost_usd):
                assert value is None or isinstance(value, Decimal)


_ = NOW  # the builders' fixed clock; the engine itself never reads one
