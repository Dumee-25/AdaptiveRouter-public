"""Routing policy documents (SPEC.md sections 9.1 and 9.2).

A policy is a typed, versioned JSON document: strategy, hard constraints and
reliability settings. Nothing in it is code or an expression, so there is
nothing to evaluate beyond reading fields (SPEC.md section 0, item 7).

Models are frozen: a parsed policy cannot change under a request that is using
it, which is what makes "published versions are immutable" hold in memory as
well as in the database.

This module checks shape and local ranges. Rules that span fields, or that need
to know what exists in the project, are in ``validation.py``.
"""

import hashlib
import json
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

SCHEMA_VERSION = 1
NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"

Strategy = Literal[
    "fixed", "priority", "lowest_estimated_cost", "lowest_predicted_latency", "weighted"
]
MissingQuality = Literal["conservative_prior", "disable_weight", "reject"]
MissingEvaluation = Literal["reject", "warn"]
LatencyMetric = Literal["duration", "ttfb"]
# Which figure of a quality result a rule uses: the pass rate seen, or the lower end of
# its 95% interval (statistics.wilson_interval), which a small sample cannot flatter.
QualityBasis = Literal["pass_rate", "lower_bound"]
DEFAULT_QUALITY_BASIS: QualityBasis = "pass_rate"

Weight = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
Alias = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")]
TaskClassName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _QualityBased(_Model):
    """A rule that reads a quality result, and on which basis.

    ``quality_basis`` was added after policies had been published (ADR 0046). It is
    written only when it is not the default, so the canonical form and the hash of
    every document published before it stay what they were.
    """

    quality_basis: QualityBasis = DEFAULT_QUALITY_BASIS

    @model_serializer(mode="wrap")
    def _omit_default_basis(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.quality_basis == DEFAULT_QUALITY_BASIS:
            data.pop("quality_basis", None)
        return data


class ObjectiveWeights(_Model):
    cost: Weight = 0.0
    latency: Weight = 0.0
    reliability: Weight = 0.0
    quality: Weight = 0.0


class Bounds(_Model):
    min: float = Field(allow_inf_nan=False)
    max: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def _ordered(self) -> "Bounds":
        if not self.max > self.min:
            raise ValueError("max must be greater than min")
        return self


class Normalization(_Model):
    """Fixed reference ranges tied to the published policy (SPEC.md section 7.6).

    Utilities are scaled against these, never against whichever candidates
    happen to be present, so a score means the same thing from one request to
    the next.
    """

    type: Literal["fixed_bounds"]
    expected_cost_usd: Bounds
    expected_latency_ms: Bounds
    reliability: Bounds
    quality: Bounds


class OutputTokenEstimate(_Model):
    """Inputs to the output-token rule (SPEC.md section 7.4)."""

    source: Literal["rolling_average"]
    min_samples: int = Field(ge=1)
    default_output_tokens: int = Field(ge=1)
    max_output_tokens_bound: int = Field(ge=1)


class Routing(_QualityBased):
    # quality_basis (weighted): what the quality objective scores.
    strategy: Strategy
    # The pool `tenax/auto` and `tenax/<task-class>` route within.
    allowed_model_aliases: list[Alias] = Field(min_length=1)
    # Accepted for compatibility with SPEC.md section 9.2. Routing uses the
    # request's task class (SPEC.md section 5.4), not this field.
    task_class: TaskClassName = "general"
    # weighted
    objective_weights: ObjectiveWeights | None = None
    normalization: Normalization | None = None
    missing_quality: MissingQuality | None = None
    # fixed
    fixed_alias: Alias | None = None
    fallback_aliases: list[Alias] = Field(default_factory=list)
    # priority
    priority_order: list[Alias] | None = None
    # lowest_predicted_latency: which prediction to compare
    latency_metric: LatencyMetric = "duration"
    output_token_estimate: OutputTokenEstimate


class QualityGate(_QualityBased):
    """A pass/fail eligibility rule built from labelled examples (SPEC.md section 7.8).

    ``quality_basis: lower_bound`` also holds the lower end of the pass rate's interval
    to ``min_pass_rate``. It can only make the gate stricter.
    """

    task_class: TaskClassName
    evaluation_set: str = Field(min_length=1, max_length=100)
    min_pass_rate: Decimal = Field(ge=Decimal(0), le=Decimal(1))
    min_samples: int = Field(ge=1)
    missing_evaluation: MissingEvaluation = "reject"


class Constraints(_Model):
    require_streaming_compatibility: bool = False
    max_estimated_request_cost_usd: Decimal | None = Field(default=None, gt=Decimal(0))
    deadline_ms: int = Field(gt=0)
    # Empty means "no restriction at the policy level". The project's own
    # allowlist still applies.
    provider_allowlist: list[str] = Field(default_factory=list)
    allowed_regions: list[str] = Field(default_factory=list)
    unknown_price_behavior: Literal["reject"] = "reject"
    quality_gates: list[QualityGate] = Field(default_factory=list)


class Reliability(_Model):
    max_total_attempts: int = Field(ge=1)
    retry_transient_statuses: list[int] = Field(default_factory=list)
    fallback_before_first_byte: bool = True
    # A different model must never continue a stream (SPEC.md section 5.6).
    fallback_after_first_byte: Literal[False] = False
    timeout_connect_ms: int = Field(gt=0)
    timeout_first_byte_ms: int = Field(gt=0)


class Execution(_Model):
    mode: Literal["proxy"] = "proxy"


class Telemetry(_Model):
    # Content retention controls arrive later (SPEC.md section 13.3); until then
    # the only valid setting is the privacy default.
    prompt_retention: Literal["disabled"] = "disabled"
    response_retention: Literal["disabled"] = "disabled"


class PolicyDocument(_Model):
    schema_version: Literal[1]
    name: str = Field(pattern=NAME_PATTERN)
    # Informational: the project this document was written for.
    project_scope: str | None = None
    routing: Routing
    constraints: Constraints
    reliability: Reliability
    execution: Execution = Field(default_factory=Execution)
    telemetry: Telemetry = Field(default_factory=Telemetry)


def canonical_json(document: PolicyDocument) -> str:
    """The one serialization used for storage and hashing: sorted keys, no spaces."""
    payload = document.model_dump(mode="json")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def document_hash(document: PolicyDocument) -> str:
    """SHA-256 of the canonical form. Equal policies hash equal, whatever their field order."""
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()
