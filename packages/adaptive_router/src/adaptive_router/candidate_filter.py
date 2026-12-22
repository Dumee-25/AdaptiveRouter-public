"""Hard constraints (SPEC.md sections 7.2 and 7.8).

These run **before** scoring and are never traded against it: a candidate that
breaks one is removed with a reason code, however good its score would have
been. If the router cannot show that a candidate satisfies a requirement, the
candidate is ineligible; it never gets the benefit of the doubt.

Every failing reason is collected, not just the first, so an explanation shows
the complete picture.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from adaptive_router.explain import Ineligible, QualityEstimate
from adaptive_router.policies import Constraints, PolicyDocument, QualityGate
from adaptive_router.statistics import wilson_interval
from adaptive_router.types import (
    USD,
    Candidate,
    EvaluationSetInfo,
    QualityResult,
    RoutingRequest,
)

SOURCE_GATE: Final = "gate_result"
SOURCE_EVALUATION: Final = "evaluation_result"


@dataclass(frozen=True, slots=True)
class Facts:
    """Numbers the constraints are checked against, computed once per candidate."""

    input_tokens: int
    reservation_output_tokens: int
    reservation_cost: Decimal | None
    ttfb_ms: int | None
    duration_ms: int | None


@dataclass(frozen=True, slots=True)
class QualityEvidence:
    """What is known about a candidate's quality for this request's task class."""

    estimate: QualityEstimate | None
    source: str | None
    reasons: tuple[Ineligible, ...] = ()
    warnings: tuple[Ineligible, ...] = ()


def _estimate(result: QualityResult) -> QualityEstimate:
    """A result as a prior: the rate, how many samples it rests on and its interval."""
    return QualityEstimate(
        pass_rate=float(result.pass_rate),
        samples=result.sample_count,
        interval=wilson_interval(float(result.pass_rate), result.sample_count),
        evaluation_set=result.evaluation_set,
        evaluation_set_version=result.evaluation_set_version,
        capability_version=result.capability_version,
        evaluated_at=result.evaluated_at,
    )


def _current_result(
    results: tuple[QualityResult, ...], evaluation_set: EvaluationSetInfo, candidate: Candidate
) -> tuple[QualityResult | None, bool]:
    """The result valid for this set and deployment version, and whether a stale one exists."""
    matching = [r for r in results if r.evaluation_set == evaluation_set.name]
    matching = [r for r in matching if r.deployment_alias == candidate.alias]
    current = [
        r
        for r in matching
        if r.evaluation_set_version == evaluation_set.version
        and r.capability_version == candidate.capability_version
    ]
    if current:
        return max(current, key=lambda r: r.evaluated_at), False
    return None, bool(matching)


def _gate_for(constraints: Constraints, task_class: str) -> QualityGate | None:
    for gate in constraints.quality_gates:
        if gate.task_class == task_class:
            return gate
    return None


def gather_quality(
    *,
    candidate: Candidate,
    request: RoutingRequest,
    policy: PolicyDocument,
    evaluation_sets: dict[str, EvaluationSetInfo] | None,
    results: tuple[QualityResult, ...],
) -> QualityEvidence:
    """Apply the policy's quality gate for this task class, and report the evidence found.

    A result is valid only for the evaluation-set version and the deployment
    capability version it ran on. Changing either makes it stale, and a stale or
    missing result is handled by the gate's ``missing_evaluation`` setting.
    """
    sets = evaluation_sets or {}
    gate = _gate_for(policy.constraints, request.task_class)

    if gate is not None:
        evaluation_set = sets.get(gate.evaluation_set)
        result, has_stale = (
            _current_result(results, evaluation_set, candidate)
            if evaluation_set is not None
            else (None, False)
        )
        if result is None:
            code = (
                Ineligible.QUALITY_EVALUATION_STALE
                if has_stale
                else Ineligible.QUALITY_EVALUATION_MISSING
            )
            if gate.missing_evaluation == "reject":
                return QualityEvidence(None, None, reasons=(code,))
            return QualityEvidence(None, None, warnings=(code,))

        reasons: list[Ineligible] = []
        if result.sample_count < gate.min_samples:
            reasons.append(Ineligible.QUALITY_SAMPLES_TOO_FEW)
        if result.pass_rate < gate.min_pass_rate:
            reasons.append(Ineligible.QUALITY_GATE_FAILED)
        estimate = _estimate(result)
        if (
            gate.quality_basis == "lower_bound"
            and result.pass_rate >= gate.min_pass_rate
            and estimate.interval.lower < float(gate.min_pass_rate)
        ):
            reasons.append(Ineligible.QUALITY_LOWER_BOUND_BELOW_GATE)
        return QualityEvidence(estimate, SOURCE_GATE, reasons=tuple(reasons))

    # No gate: use whatever current evidence exists for this task class, so a
    # weighted `quality` objective has something real to score.
    best: QualityResult | None = None
    for evaluation_set in sets.values():
        if evaluation_set.task_class != request.task_class:
            continue
        result, _ = _current_result(results, evaluation_set, candidate)
        if result is not None and (best is None or result.evaluated_at > best.evaluated_at):
            best = result
    if best is not None:
        return QualityEvidence(_estimate(best), SOURCE_EVALUATION)
    return QualityEvidence(None, None)


def constraint_reasons(
    *,
    candidate: Candidate,
    request: RoutingRequest,
    policy: PolicyDocument,
    facts: Facts,
    quality: QualityEvidence,
    quality_evidence_required: bool,
    budget_remaining_usd: Decimal | None = None,
) -> list[Ineligible]:
    constraints = policy.constraints
    capabilities = candidate.capabilities
    reasons: list[Ineligible] = []

    if not candidate.enabled:
        reasons.append(Ineligible.DEPLOYMENT_DISABLED)
    if candidate.circuit_open:
        reasons.append(Ineligible.CIRCUIT_OPEN)

    if constraints.provider_allowlist and candidate.provider not in constraints.provider_allowlist:
        reasons.append(Ineligible.PROVIDER_NOT_ALLOWED)

    if constraints.allowed_regions:
        # A strict region rule needs a region that is both known and verified.
        if candidate.region is None or not candidate.region_verified:
            reasons.append(Ineligible.REGION_UNVERIFIED)
        elif candidate.region not in constraints.allowed_regions:
            reasons.append(Ineligible.REGION_NOT_ALLOWED)

    if not capabilities.chat:
        reasons.append(Ineligible.CAPABILITY_CHAT_MISSING)
    if (request.needs_streaming or constraints.require_streaming_compatibility) and (
        not capabilities.streaming
    ):
        reasons.append(Ineligible.CAPABILITY_STREAMING_MISSING)
    if "system" in request.roles and not capabilities.system_messages:
        reasons.append(Ineligible.CAPABILITY_SYSTEM_MESSAGES_MISSING)
    if "developer" in request.roles and not capabilities.developer_role:
        reasons.append(Ineligible.CAPABILITY_DEVELOPER_ROLE_MISSING)

    limit = capabilities.max_output_tokens
    if request.max_tokens is not None and limit is not None and request.max_tokens > limit:
        reasons.append(Ineligible.MAX_TOKENS_EXCEEDS_LIMIT)
    window = capabilities.context_window
    if window is not None and facts.input_tokens + facts.reservation_output_tokens > window:
        reasons.append(Ineligible.CONTEXT_WINDOW_EXCEEDED)

    # unknown_price_behavior is "reject": no price means no way to bound the cost.
    if candidate.rate_card is None:
        reasons.append(Ineligible.PRICE_UNKNOWN)
    elif candidate.rate_card.currency != USD:
        reasons.append(Ineligible.PRICE_CURRENCY_UNSUPPORTED)
    else:
        cap = constraints.max_estimated_request_cost_usd
        # The cap is held against the reservation upper bound, so a verbose
        # answer cannot breach it (SPEC.md sections 7.2 and 14.2).
        if cap is not None and facts.reservation_cost is not None and facts.reservation_cost > cap:
            reasons.append(Ineligible.COST_ABOVE_LIMIT)
        # The same upper bound is what a hard budget must be able to reserve.
        if (
            budget_remaining_usd is not None
            and facts.reservation_cost is not None
            and facts.reservation_cost > budget_remaining_usd
        ):
            reasons.append(Ineligible.BUDGET_INSUFFICIENT)

    if candidate.latency is None or facts.ttfb_ms is None or facts.duration_ms is None:
        reasons.append(Ineligible.LATENCY_UNKNOWN)
    else:
        if facts.ttfb_ms > policy.reliability.timeout_first_byte_ms:
            reasons.append(Ineligible.FIRST_BYTE_EXCEEDS_TIMEOUT)
        # A stream may legitimately outlast the deadline; it has its own cap.
        if not request.needs_streaming and facts.duration_ms > constraints.deadline_ms:
            reasons.append(Ineligible.DEADLINE_EXCEEDED)

    reasons.extend(quality.reasons)
    if quality_evidence_required and quality.estimate is None and not quality.reasons:
        reasons.append(Ineligible.QUALITY_EVIDENCE_REQUIRED)

    return reasons
