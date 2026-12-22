"""The structured decision explanation (SPEC.md section 7.7).

Persisted fields, not generated prose: every value here is something the engine
computed from its inputs. The explanation reflects decision-time observations;
it is never recomputed from today's data.
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from adaptive_router.feature_extraction import TokenEstimate
from adaptive_router.statistics import CONFIDENCE_LEVEL, Interval

# 2 (Phase 4): the CIRCUIT_OPEN and BUDGET_INSUFFICIENT reason codes, and the
# `budget_remaining_usd` field.
# 3 (Phase 6): the `request` block, the features the decision was made from (never
# content), so Tenax Lab can replay a recorded decision exactly.
# 4 (Phase 8): a candidate's `quality` says what it rests on (samples, 95% interval,
# evaluation set and versions) and what was scored; the margin says whether the quality
# intervals overlap; the QUALITY_LOWER_BOUND_BELOW_GATE reason code.
# Earlier decisions are stored as they were.
EXPLANATION_SCHEMA_VERSION = 4
_SCORE_PLACES = 6


class Ineligible(StrEnum):
    """Why a candidate was removed before scoring. Hard constraints are never traded off."""

    UNKNOWN_ALIAS = "UNKNOWN_ALIAS"
    DEPLOYMENT_DISABLED = "DEPLOYMENT_DISABLED"
    PROVIDER_NOT_ALLOWED = "PROVIDER_NOT_ALLOWED"
    REGION_NOT_ALLOWED = "REGION_NOT_ALLOWED"
    REGION_UNVERIFIED = "REGION_UNVERIFIED"
    CAPABILITY_CHAT_MISSING = "CAPABILITY_CHAT_MISSING"
    CAPABILITY_STREAMING_MISSING = "CAPABILITY_STREAMING_MISSING"
    CAPABILITY_SYSTEM_MESSAGES_MISSING = "CAPABILITY_SYSTEM_MESSAGES_MISSING"
    CAPABILITY_DEVELOPER_ROLE_MISSING = "CAPABILITY_DEVELOPER_ROLE_MISSING"
    MAX_TOKENS_EXCEEDS_LIMIT = "MAX_TOKENS_EXCEEDS_LIMIT"
    CONTEXT_WINDOW_EXCEEDED = "CONTEXT_WINDOW_EXCEEDED"
    PRICE_UNKNOWN = "PRICE_UNKNOWN"
    PRICE_CURRENCY_UNSUPPORTED = "PRICE_CURRENCY_UNSUPPORTED"
    COST_ABOVE_LIMIT = "COST_ABOVE_LIMIT"
    LATENCY_UNKNOWN = "LATENCY_UNKNOWN"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    FIRST_BYTE_EXCEEDS_TIMEOUT = "FIRST_BYTE_EXCEEDS_TIMEOUT"
    QUALITY_GATE_FAILED = "QUALITY_GATE_FAILED"
    QUALITY_SAMPLES_TOO_FEW = "QUALITY_SAMPLES_TOO_FEW"
    QUALITY_EVALUATION_MISSING = "QUALITY_EVALUATION_MISSING"
    QUALITY_EVALUATION_STALE = "QUALITY_EVALUATION_STALE"
    QUALITY_EVIDENCE_REQUIRED = "QUALITY_EVIDENCE_REQUIRED"
    # Schema version 2. The deployment's circuit breaker is open (SPEC.md section 8.3).
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    # Schema version 2. The reservation upper bound is more than the project's hard
    # budget has left for the current period (SPEC.md section 14.2).
    BUDGET_INSUFFICIENT = "BUDGET_INSUFFICIENT"
    # Schema version 4. The pass rate reaches the gate's bar but the lower end of its
    # interval does not, and the gate asks for that (quality_basis: lower_bound).
    QUALITY_LOWER_BOUND_BELOW_GATE = "QUALITY_LOWER_BOUND_BELOW_GATE"


class SelectionReason(StrEnum):
    HIGHEST_ELIGIBLE_WEIGHTED_SCORE = "HIGHEST_ELIGIBLE_WEIGHTED_SCORE"
    LOWEST_ESTIMATED_COST = "LOWEST_ESTIMATED_COST"
    LOWEST_PREDICTED_LATENCY = "LOWEST_PREDICTED_LATENCY"
    PRIORITY_ORDER_FIRST_ELIGIBLE = "PRIORITY_ORDER_FIRST_ELIGIBLE"
    FIXED_ALIAS = "FIXED_ALIAS"
    FIXED_FALLBACK = "FIXED_FALLBACK"
    EXPLICIT_ALIAS = "EXPLICIT_ALIAS"
    NO_ELIGIBLE_CANDIDATE = "NO_ELIGIBLE_CANDIDATE"


class FlipUnavailable(StrEnum):
    REQUIRED_UTILITY_ABOVE_BOUND = "REQUIRED_UTILITY_ABOVE_BOUND"
    OBJECTIVE_HAS_ZERO_WEIGHT = "OBJECTIVE_HAS_ZERO_WEIGHT"


@dataclass(frozen=True, slots=True)
class QualityEstimate:
    """A quality prior and what it rests on (SPEC.md section 7.8): never a bare number."""

    pass_rate: float
    samples: int
    interval: Interval
    evaluation_set: str
    evaluation_set_version: int
    capability_version: int
    evaluated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "interval": {"confidence": CONFIDENCE_LEVEL, **self.interval.to_dict()},
            "evaluation_set": self.evaluation_set,
            "evaluation_set_version": self.evaluation_set_version,
            "capability_version": self.capability_version,
            "evaluated_at": self.evaluated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class CandidateEvaluation:
    alias: str
    provider: str | None
    eligible: bool
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    estimated_cost_usd: Decimal | None = None
    reservation_cost_usd: Decimal | None = None
    output_tokens: TokenEstimate | None = None
    reservation_output_tokens: TokenEstimate | None = None
    predicted_latency_ms: int | None = None
    reliability: float | None = None
    # The pass rate observed, where it came from and what it rests on...
    quality: float | None = None
    quality_source: str | None = None
    quality_estimate: QualityEstimate | None = None
    # ...and the figure a weighted policy scored: the pass rate, or its lower bound.
    quality_scored: float | None = None
    price_source: str | None = None
    price_verified: bool | None = None
    utilities: dict[str, float] | None = None
    contributions: dict[str, float] | None = None
    score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"deployment": self.alias, "eligible": self.eligible}
        if self.provider is not None:
            out["provider"] = self.provider
        if self.reasons:
            out["reasons"] = list(self.reasons)
        if self.warnings:
            out["warnings"] = list(self.warnings)
        if self.estimated_cost_usd is not None:
            out["estimated_cost_usd"] = str(self.estimated_cost_usd)
        if self.reservation_cost_usd is not None:
            out["reservation_cost_usd"] = str(self.reservation_cost_usd)
        if self.output_tokens is not None:
            out["output_tokens"] = _tokens(self.output_tokens)
        if self.reservation_output_tokens is not None:
            out["reservation_output_tokens"] = _tokens(self.reservation_output_tokens)
        if self.predicted_latency_ms is not None:
            out["predicted_latency_ms"] = self.predicted_latency_ms
        if self.reliability is not None:
            out["reliability"] = round(self.reliability, _SCORE_PLACES)
        if self.quality is not None or self.quality_source is not None:
            out["quality"] = {
                "value": None if self.quality is None else round(self.quality, _SCORE_PLACES),
                "source": self.quality_source,
            }
            if self.quality_estimate is not None:
                out["quality"].update(self.quality_estimate.to_dict())
            if self.quality_scored is not None:
                out["quality"]["scored"] = round(self.quality_scored, _SCORE_PLACES)
        if self.price_source is not None:
            out["price"] = {"source": self.price_source, "verified": self.price_verified}
        if self.utilities is not None:
            out["utilities"] = _rounded(self.utilities)
        if self.score is not None:
            out["score"] = round(self.score, _SCORE_PLACES)
        if self.contributions is not None:
            out["contributions"] = _rounded(self.contributions)
        return out


@dataclass(frozen=True, slots=True)
class FlipCondition:
    """What the runner-up would need, on one objective alone, to tie the winner."""

    objective: str
    achievable: bool
    runner_up_needs: dict[str, Any] | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"objective": self.objective, "achievable": self.achievable}
        if self.runner_up_needs is not None:
            out["runner_up_needs"] = self.runner_up_needs
        if self.reason is not None:
            out["reason"] = self.reason
        return out


@dataclass(frozen=True, slots=True)
class Margin:
    """The gap to the runner-up. It is not a confidence or a probability (SPEC.md 7.7)."""

    runner_up: str
    score_margin: float | None = None
    # For strategies that compare one value: {"metric": ..., "selected": ..., "runner_up": ...}
    compared: dict[str, Any] | None = None
    flip_conditions: tuple[FlipCondition, ...] = ()
    # Weighted, with quality scored for both: whether their 95% intervals overlap, that
    # is, whether the evidence is too thin to say which of the two is better.
    quality_intervals_overlap: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"runner_up_deployment": self.runner_up}
        if self.score_margin is not None:
            out["score_margin"] = round(self.score_margin, _SCORE_PLACES)
        if self.compared is not None:
            out["compared"] = self.compared
        if self.flip_conditions:
            out["flip_conditions"] = [flip.to_dict() for flip in self.flip_conditions]
        if self.quality_intervals_overlap is not None:
            out["quality_intervals_overlap"] = self.quality_intervals_overlap
        return out


@dataclass(frozen=True, slots=True)
class RequestFeatures:
    """What the decision knew of the request: sizes and flags, never its content.

    Recorded with the decision (schema version 3) so that a replay re-decides on
    exactly these inputs rather than on what can be inferred from the estimates.
    """

    input_chars: int
    roles: tuple[str, ...]
    max_tokens: int | None
    streaming: bool
    explicit_alias: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_chars": self.input_chars,
            "roles": list(self.roles),
            "max_tokens": self.max_tokens,
            "streaming": self.streaming,
            "explicit_alias": self.explicit_alias,
        }


@dataclass(frozen=True, slots=True)
class Decision:
    policy_name: str
    strategy: str
    task_class: str
    selected: str | None
    selection_reason: str
    candidates: tuple[CandidateEvaluation, ...]
    # Eligible aliases, best first. After the selected one these are the backups
    # pre-stream fallback may use; they already passed every hard constraint.
    ranking: tuple[str, ...]
    input_tokens: TokenEstimate
    selected_score: float | None = None
    margin: Margin | None = None
    quality_weight_disabled: bool = False
    evaluation_ms: float = 0.0
    # What the project's tightest hard budget had left when the decision was made;
    # None when no hard budget applies.
    budget_remaining_usd: Decimal | None = None
    # The features the decision was made from (schema version 3).
    request: RequestFeatures | None = None
    schema_version: int = field(default=EXPLANATION_SCHEMA_VERSION)

    def candidate(self, alias: str) -> CandidateEvaluation | None:
        for evaluation in self.candidates:
            if evaluation.alias == alias:
                return evaluation
        return None

    def to_dict(self, *, policy_version: int | None = None) -> dict[str, Any]:
        policy: dict[str, Any] = {"name": self.policy_name}
        if policy_version is not None:
            policy["version"] = policy_version
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "policy": policy,
            "strategy": self.strategy,
            "task_class": self.task_class,
            "selected_deployment": self.selected,
            "selection_reason": self.selection_reason,
            "ranking": list(self.ranking),
            "estimates": {"input_tokens": _tokens(self.input_tokens)},
            "candidates": [c.to_dict() for c in self.candidates],
            "evaluation_ms": round(self.evaluation_ms, 3),
        }
        if self.selected_score is not None:
            out["selected_score"] = round(self.selected_score, _SCORE_PLACES)
        if self.margin is not None:
            out["margin"] = self.margin.to_dict()
        if self.quality_weight_disabled:
            out["quality_weight_disabled"] = True
        if self.budget_remaining_usd is not None:
            out["budget_remaining_usd"] = str(self.budget_remaining_usd)
        if self.request is not None:
            out["request"] = self.request.to_dict()
        return out


def _tokens(estimate: TokenEstimate) -> dict[str, Any]:
    return {"tokens": estimate.tokens, "source": estimate.source}


def _rounded(values: dict[str, float]) -> dict[str, float]:
    return {key: round(value, _SCORE_PLACES) for key, value in values.items()}
