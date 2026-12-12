"""Tenax AdaptiveRouter: routing policies and the deterministic decision engine.

Pure Python with no I/O. The gateway calls ``decide`` on the hot path; the
control plane uses the same package to validate policies before they are
published, and Lab will use it to replay workloads.
"""

from adaptive_router.engine import PolicyConfigurationError, decide
from adaptive_router.explain import (
    EXPLANATION_SCHEMA_VERSION,
    CandidateEvaluation,
    Decision,
    FlipCondition,
    Ineligible,
    Margin,
    RequestFeatures,
    SelectionReason,
)
from adaptive_router.feature_extraction import (
    TokenEstimate,
    cost_usd,
    estimate_input_tokens,
    estimate_output_tokens,
    predicted_latency_ms,
    reservation_output_bound,
)
from adaptive_router.policies import (
    SCHEMA_VERSION,
    PolicyDocument,
    QualityGate,
    canonical_json,
    document_hash,
)
from adaptive_router.types import (
    USD,
    Candidate,
    CapabilityProfile,
    EvaluationSetInfo,
    LatencyPrior,
    OutputTokenStats,
    QualityResult,
    RateCard,
    RoutingInputs,
    RoutingRequest,
    TokenStat,
)
from adaptive_router.validation import (
    Issue,
    PolicyContext,
    ValidationReport,
    parse_and_validate,
    parse_policy,
    validate_policy,
)

__all__ = [
    "EXPLANATION_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "USD",
    "Candidate",
    "CandidateEvaluation",
    "CapabilityProfile",
    "Decision",
    "EvaluationSetInfo",
    "FlipCondition",
    "Ineligible",
    "Issue",
    "LatencyPrior",
    "Margin",
    "OutputTokenStats",
    "PolicyConfigurationError",
    "PolicyContext",
    "PolicyDocument",
    "QualityGate",
    "QualityResult",
    "RateCard",
    "RequestFeatures",
    "RoutingInputs",
    "RoutingRequest",
    "SelectionReason",
    "TokenEstimate",
    "TokenStat",
    "ValidationReport",
    "canonical_json",
    "cost_usd",
    "decide",
    "document_hash",
    "estimate_input_tokens",
    "estimate_output_tokens",
    "parse_and_validate",
    "parse_policy",
    "predicted_latency_ms",
    "reservation_output_bound",
    "validate_policy",
]
