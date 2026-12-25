"""AdaptiveRouter's decision engine (SPEC.md section 7).

``decide`` is a pure function from one snapshot of inputs to a ``Decision``:

    pool -> estimates -> hard constraints -> strategy -> ranking, margin

It does no I/O and reads no clock, so the same inputs always give the same
decision, and a shadow policy can be evaluated against exactly the snapshot the
served decision used (SPEC.md section 7.10). Hard constraints are applied
before any scoring and are never weakened to obtain a better score.
"""

import time
from dataclasses import dataclass, replace
from decimal import Decimal

from adaptive_router.candidate_filter import Facts, constraint_reasons, gather_quality
from adaptive_router.explain import (
    CandidateEvaluation,
    Decision,
    Ineligible,
    Margin,
    RequestFeatures,
    SelectionReason,
)
from adaptive_router.feature_extraction import (
    cost_usd,
    estimate_input_tokens,
    estimate_output_tokens,
    predicted_latency_ms,
    reservation_output_bound,
)
from adaptive_router.scoring import (
    effective_weights,
    flip_conditions,
    higher_is_better,
    lower_is_better,
    tie_key,
    weighted_score,
)
from adaptive_router.types import USD, Candidate, EvaluationSetInfo, RoutingInputs

STRATEGY_EXPLICIT = "explicit"
QUALITY_CONSERVATIVE = "conservative_prior"


class PolicyConfigurationError(Exception):
    """A policy that should have been rejected at publish time reached the engine."""


@dataclass(frozen=True, slots=True)
class _Eligible:
    evaluation: CandidateEvaluation
    cost: Decimal
    latency: int  # in the policy's latency metric
    duration: int
    # What a weighted policy scores: the pass rate, or the lower end of its interval.
    quality: float | None


@dataclass(frozen=True, slots=True)
class _ScoreDetail:
    score: float
    contributions: dict[str, float]
    utilities: dict[str, float]
    quality_source: str | None
    quality_scored: float | None


def decide(inputs: RoutingInputs) -> Decision:
    started = time.perf_counter()
    request = inputs.request
    policy = inputs.policy
    routing = policy.routing
    explicit = request.explicit_alias is not None
    input_estimate = estimate_input_tokens(request.input_chars)
    evaluation_sets = dict(inputs.evaluation_sets)

    if request.explicit_alias is not None:
        names = [request.explicit_alias]
    elif routing.strategy == "fixed" and routing.fixed_alias is not None:
        names = [routing.fixed_alias, *routing.fallback_aliases]
    elif routing.strategy == "priority" and routing.priority_order:
        names = list(routing.priority_order)
    else:
        names = list(routing.allowed_model_aliases)

    weights_cfg = routing.objective_weights
    quality_required = (
        routing.strategy == "weighted"
        and not explicit
        and weights_cfg is not None
        and weights_cfg.quality > 0
        and routing.missing_quality == "reject"
    )

    evaluations: dict[str, CandidateEvaluation] = {}
    eligible: list[_Eligible] = []

    for alias in names:
        candidate = inputs.candidates.get(alias)
        if candidate is None:
            evaluations[alias] = CandidateEvaluation(
                alias, None, False, reasons=(Ineligible.UNKNOWN_ALIAS,)
            )
            continue
        evaluation, entry = _evaluate(
            candidate=candidate,
            inputs=inputs,
            input_tokens=input_estimate.tokens,
            evaluation_sets=evaluation_sets,
            quality_required=quality_required,
        )
        evaluations[alias] = evaluation
        if entry is not None:
            eligible.append(entry)

    ranked, reason, score_by_alias, margin, disabled = _select(
        inputs=inputs, eligible=eligible, explicit=explicit
    )
    for alias, detail in score_by_alias.items():
        evaluations[alias] = replace(
            evaluations[alias],
            quality_source=detail.quality_source,
            quality_scored=detail.quality_scored,
            utilities=detail.utilities,
            contributions=detail.contributions,
            score=detail.score,
        )

    selected = ranked[0] if ranked else None
    selected_score = score_by_alias[selected].score if selected in score_by_alias else None
    return Decision(
        policy_name=policy.name,
        strategy=STRATEGY_EXPLICIT if explicit else routing.strategy,
        task_class=request.task_class,
        selected=selected,
        selection_reason=reason,
        candidates=tuple(evaluations[alias] for alias in names),
        ranking=tuple(ranked),
        input_tokens=input_estimate,
        selected_score=selected_score,
        margin=margin,
        quality_weight_disabled=disabled,
        evaluation_ms=(time.perf_counter() - started) * 1000,
        budget_remaining_usd=inputs.budget_remaining_usd,
        request=RequestFeatures(
            input_chars=max(0, request.input_chars),
            roles=tuple(sorted(request.roles)),
            max_tokens=request.max_tokens,
            streaming=request.needs_streaming,
            explicit_alias=request.explicit_alias,
        ),
    )


def _evaluate(
    *,
    candidate: Candidate,
    inputs: RoutingInputs,
    input_tokens: int,
    evaluation_sets: dict[str, EvaluationSetInfo],
    quality_required: bool,
) -> tuple[CandidateEvaluation, _Eligible | None]:
    request = inputs.request
    policy = inputs.policy
    routing = policy.routing
    alias = candidate.alias

    output = estimate_output_tokens(
        policy=routing.output_token_estimate,
        stats=inputs.output_stats,
        alias=alias,
        max_tokens=request.max_tokens,
    )
    reservation = reservation_output_bound(
        policy=routing.output_token_estimate,
        capabilities=candidate.capabilities,
        max_tokens=request.max_tokens,
    )

    cost: Decimal | None = None
    reservation_cost: Decimal | None = None
    rate = candidate.rate_card
    if rate is not None and rate.currency == USD:
        cost = cost_usd(rate, input_tokens=input_tokens, output_tokens=output.tokens)
        reservation_cost = cost_usd(
            rate, input_tokens=input_tokens, output_tokens=reservation.tokens
        )

    ttfb: int | None = None
    duration: int | None = None
    if candidate.latency is not None:
        ttfb = predicted_latency_ms(candidate.latency, output_tokens=output.tokens, metric="ttfb")
        duration = predicted_latency_ms(
            candidate.latency, output_tokens=output.tokens, metric="duration"
        )

    quality = gather_quality(
        candidate=candidate,
        request=request,
        policy=policy,
        evaluation_sets=evaluation_sets,
        results=inputs.quality_results,
    )
    reasons = constraint_reasons(
        candidate=candidate,
        request=request,
        policy=policy,
        facts=Facts(
            input_tokens=input_tokens,
            reservation_output_tokens=reservation.tokens,
            reservation_cost=reservation_cost,
            ttfb_ms=ttfb,
            duration_ms=duration,
        ),
        quality=quality,
        quality_evidence_required=quality_required,
        budget_remaining_usd=inputs.budget_remaining_usd,
    )

    metric_value = ttfb if routing.latency_metric == "ttfb" else duration
    if not reasons and (cost is None or metric_value is None or duration is None):
        reasons.append(Ineligible.PRICE_UNKNOWN)  # unreachable by construction; fail closed

    warnings = [str(code) for code in quality.warnings]
    if candidate.reliability is None:
        warnings.append("RELIABILITY_UNKNOWN")

    estimate = quality.estimate
    evaluation = CandidateEvaluation(
        alias=alias,
        provider=candidate.provider,
        eligible=not reasons,
        reasons=tuple(str(reason) for reason in reasons),
        warnings=tuple(warnings),
        estimated_cost_usd=cost,
        reservation_cost_usd=reservation_cost,
        output_tokens=output,
        reservation_output_tokens=reservation,
        predicted_latency_ms=metric_value,
        reliability=candidate.reliability,
        quality=None if estimate is None else estimate.pass_rate,
        quality_source=quality.source,
        quality_estimate=estimate,
        price_source=None if rate is None else rate.source,
        price_verified=None if rate is None else rate.verified,
    )
    if reasons or cost is None or metric_value is None or duration is None:
        return evaluation, None
    scored = None
    if estimate is not None:
        scored = (
            estimate.interval.lower
            if routing.quality_basis == "lower_bound"
            else estimate.pass_rate
        )
    entry = _Eligible(
        evaluation=evaluation,
        cost=cost,
        latency=metric_value,
        duration=duration,
        quality=scored,
    )
    return evaluation, entry


def _select(
    *, inputs: RoutingInputs, eligible: list[_Eligible], explicit: bool
) -> tuple[list[str], str, dict[str, _ScoreDetail], Margin | None, bool]:
    routing = inputs.policy.routing
    none: dict[str, _ScoreDetail] = {}

    if not eligible:
        return [], SelectionReason.NO_ELIGIBLE_CANDIDATE, none, None, False

    if explicit:
        return [eligible[0].evaluation.alias], SelectionReason.EXPLICIT_ALIAS, none, None, False

    strategy = routing.strategy
    if strategy in ("fixed", "priority"):
        order = (
            [routing.fixed_alias or "", *routing.fallback_aliases]
            if strategy == "fixed"
            else list(routing.priority_order or [])
        )
        position = {alias: index for index, alias in enumerate(order)}
        ranked = sorted(eligible, key=lambda e: position[e.evaluation.alias])
        names = [e.evaluation.alias for e in ranked]
        if strategy == "fixed":
            reason = (
                SelectionReason.FIXED_ALIAS
                if names[0] == routing.fixed_alias
                else SelectionReason.FIXED_FALLBACK
            )
        else:
            reason = SelectionReason.PRIORITY_ORDER_FIRST_ELIGIBLE
        margin = (
            Margin(
                runner_up=names[1],
                compared={
                    "metric": "order_position",
                    "selected": position[names[0]],
                    "runner_up": position[names[1]],
                },
            )
            if len(names) > 1
            else None
        )
        return names, reason, none, margin, False

    if strategy == "lowest_estimated_cost":
        ranked = sorted(eligible, key=lambda e: (e.cost, e.latency, e.evaluation.alias))
        names = [e.evaluation.alias for e in ranked]
        margin = (
            Margin(
                runner_up=names[1],
                compared={
                    "metric": "estimated_cost_usd",
                    "selected": str(ranked[0].cost),
                    "runner_up": str(ranked[1].cost),
                },
            )
            if len(ranked) > 1
            else None
        )
        return names, SelectionReason.LOWEST_ESTIMATED_COST, none, margin, False

    if strategy == "lowest_predicted_latency":
        ranked = sorted(eligible, key=lambda e: (e.latency, e.cost, e.evaluation.alias))
        names = [e.evaluation.alias for e in ranked]
        margin = (
            Margin(
                runner_up=names[1],
                compared={
                    "metric": "predicted_latency_ms",
                    "selected": ranked[0].latency,
                    "runner_up": ranked[1].latency,
                },
            )
            if len(ranked) > 1
            else None
        )
        return names, SelectionReason.LOWEST_PREDICTED_LATENCY, none, margin, False

    return _select_weighted(inputs=inputs, eligible=eligible)


def _select_weighted(
    *, inputs: RoutingInputs, eligible: list[_Eligible]
) -> tuple[list[str], str, dict[str, _ScoreDetail], Margin | None, bool]:
    routing = inputs.policy.routing
    weights_config = routing.objective_weights
    normalization = routing.normalization
    if weights_config is None or normalization is None:
        raise PolicyConfigurationError(
            "a weighted policy needs objective_weights and normalization"
        )

    quality_active = weights_config.quality > 0
    disabled = False
    if (
        quality_active
        and routing.missing_quality == "disable_weight"
        and any(e.quality is None for e in eligible)
    ):
        # One candidate without evidence would otherwise be scored on a
        # different basis, so the objective is dropped for everyone.
        quality_active, disabled = False, True
    weights = effective_weights(weights_config, quality_active=quality_active)

    details: dict[str, _ScoreDetail] = {}
    scored: list[tuple[_Eligible, float, dict[str, float]]] = []
    for entry in eligible:
        evaluation = entry.evaluation
        reliability = evaluation.reliability
        utilities: dict[str, float] = {
            "cost": lower_is_better(float(entry.cost), normalization.expected_cost_usd),
            "latency": lower_is_better(float(entry.latency), normalization.expected_latency_ms),
            # Unknown is not a free 100%: it scores as the bottom of the range.
            "reliability": 0.0
            if reliability is None
            else higher_is_better(reliability, normalization.reliability),
        }
        quality_source = evaluation.quality_source
        if "quality" in weights:
            if entry.quality is None:
                utilities["quality"] = 0.0
                quality_source = QUALITY_CONSERVATIVE
            else:
                utilities["quality"] = higher_is_better(entry.quality, normalization.quality)
        score, contributions = weighted_score(utilities, weights)
        details[evaluation.alias] = _ScoreDetail(
            score=score,
            contributions=contributions,
            utilities=utilities,
            quality_source=quality_source,
            quality_scored=entry.quality if "quality" in weights else None,
        )
        scored.append((entry, score, utilities))

    scored.sort(
        key=lambda item: (tie_key(item[1]), item[0].cost, item[0].latency, item[0].evaluation.alias)
    )
    names = [item[0].evaluation.alias for item in scored]

    margin: Margin | None = None
    if len(scored) > 1:
        winner, runner_up = scored[0], scored[1]
        gap = winner[1] - runner_up[1]
        margin = Margin(
            runner_up=runner_up[0].evaluation.alias,
            score_margin=gap,
            flip_conditions=flip_conditions(
                margin=gap,
                runner_up_utilities=runner_up[2],
                weights=weights,
                normalization=normalization,
                quality_disabled=disabled,
            ),
            quality_intervals_overlap=_quality_overlap(winner[0], runner_up[0])
            if quality_active
            else None,
        )
    return names, SelectionReason.HIGHEST_ELIGIBLE_WEIGHTED_SCORE, details, margin, disabled


def _quality_overlap(first: _Eligible, second: _Eligible) -> bool | None:
    one, two = first.evaluation.quality_estimate, second.evaluation.quality_estimate
    if one is None or two is None:
        return None
    return one.interval.overlaps(two.interval)
