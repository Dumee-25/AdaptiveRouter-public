"""Policy validation (SPEC.md section 9.3).

``parse_policy`` turns raw JSON into a ``PolicyDocument`` and reports shape
errors; ``validate_policy`` applies the rules that span fields or depend on what
exists in the project. Both return coded issues rather than raising, so a
caller can show every problem at once.

Some rules need to know the project's aliases, task classes and evaluation sets.
Callers pass that as ``PolicyContext``; rules that need it are skipped when it
is not given, and a policy is always re-checked structurally on load.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from adaptive_router.policies import PolicyDocument
from adaptive_router.statistics import samples_to_reach
from adaptive_router.types import EvaluationSetInfo

# Deterministic scoring methods the MVP quality gate supports (SPEC.md 7.8, 15.3).
SUPPORTED_SCORING_METHODS = frozenset({"exact_match", "schema_validity", "field_match"})
WEIGHT_SUM_TOLERANCE = 1e-6


@dataclass(frozen=True, slots=True)
class Issue:
    path: str
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ValidationReport:
    errors: tuple[Issue, ...] = ()
    warnings: tuple[Issue, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True, slots=True)
class PolicyContext:
    """What the policy may refer to. ``None`` means "do not check"."""

    known_aliases: frozenset[str] | None = None
    provider_by_alias: Mapping[str, str] | None = None
    region_by_alias: Mapping[str, str | None] | None = None
    task_classes: frozenset[str] | None = None
    evaluation_sets: Mapping[str, EvaluationSetInfo] | None = None
    # (evaluation set name) -> aliases that currently pass the gate's bar
    passing_aliases: Mapping[str, frozenset[str]] = field(default_factory=dict)


def parse_policy(raw: Any) -> tuple[PolicyDocument | None, ValidationReport]:
    """Shape validation. Never includes the offending input in a message."""
    try:
        return PolicyDocument.model_validate(raw), ValidationReport()
    except ValidationError as exc:
        issues = tuple(
            Issue(
                path=".".join(str(part) for part in error["loc"]) or "$",
                code=f"SCHEMA_{str(error['type']).upper()}",
                message=str(error["msg"]),
            )
            for error in exc.errors()
        )
        return None, ValidationReport(errors=issues)


def validate_policy(
    document: PolicyDocument, context: PolicyContext | None = None
) -> ValidationReport:
    context = context or PolicyContext()
    errors: list[Issue] = []
    warnings: list[Issue] = []

    def error(path: str, code: str, message: str) -> None:
        errors.append(Issue(path, code, message))

    def warn(path: str, code: str, message: str) -> None:
        warnings.append(Issue(path, code, message))

    routing = document.routing
    constraints = document.constraints
    pool = routing.allowed_model_aliases

    if len(set(pool)) != len(pool):
        error("routing.allowed_model_aliases", "DUPLICATE_ALIAS", "aliases must be unique")

    # --- strategy-specific shape -----------------------------------------
    if routing.strategy == "weighted":
        if routing.objective_weights is None:
            error(
                "routing.objective_weights", "WEIGHTS_REQUIRED", "weighted needs objective weights"
            )
        if routing.normalization is None:
            error("routing.normalization", "NORMALIZATION_REQUIRED", "weighted needs normalization")
    if routing.strategy == "fixed":
        if routing.fixed_alias is None:
            error("routing.fixed_alias", "FIXED_ALIAS_REQUIRED", "fixed needs fixed_alias")
        elif routing.fixed_alias not in pool:
            error(
                "routing.fixed_alias", "ALIAS_NOT_IN_POOL", "fixed_alias must be an allowed alias"
            )
        for alias in routing.fallback_aliases:
            if alias not in pool:
                error("routing.fallback_aliases", "ALIAS_NOT_IN_POOL", "fallbacks must be allowed")
    if routing.strategy == "priority":
        if not routing.priority_order:
            error("routing.priority_order", "PRIORITY_REQUIRED", "priority needs priority_order")
        else:
            for alias in routing.priority_order:
                if alias not in pool:
                    error("routing.priority_order", "ALIAS_NOT_IN_POOL", "order must be allowed")

    # --- weights (SPEC.md 9.3: sum to 1, non-negative, finite) ------------
    weights = routing.objective_weights
    if weights is not None:
        values = [weights.cost, weights.latency, weights.reliability, weights.quality]
        if not all(math.isfinite(v) and v >= 0 for v in values):
            error("routing.objective_weights", "WEIGHT_INVALID", "weights must be finite and >= 0")
        elif abs(sum(values) - 1.0) > WEIGHT_SUM_TOLERANCE:
            error(
                "routing.objective_weights",
                "WEIGHTS_DO_NOT_SUM_TO_ONE",
                f"weights must sum to 1, got {sum(values):.6f}",
            )
        if weights.quality > 0 and routing.missing_quality is None:
            error(
                "routing.missing_quality",
                "MISSING_QUALITY_TREATMENT_REQUIRED",
                "a nonzero quality weight needs an explicit missing_quality treatment",
            )

    if routing.quality_basis == "lower_bound" and (
        routing.strategy != "weighted" or weights is None or weights.quality <= 0
    ):
        warn(
            "routing.quality_basis",
            "QUALITY_BASIS_UNUSED",
            "only a weighted policy with a nonzero quality weight scores quality",
        )

    # --- normalization ranges ---------------------------------------------
    normalization = routing.normalization
    if normalization is not None:
        if normalization.expected_cost_usd.min < 0:
            error(
                "routing.normalization.expected_cost_usd", "BOUNDS_INVALID", "cost min must be >= 0"
            )
        if normalization.expected_latency_ms.min < 0:
            error("routing.normalization.expected_latency_ms", "BOUNDS_INVALID", "latency min >= 0")
        for name in ("reliability", "quality"):
            bounds = getattr(normalization, name)
            if bounds.min < 0 or bounds.max > 1:
                error(f"routing.normalization.{name}", "BOUNDS_INVALID", "must lie within [0, 1]")

    # --- output-token estimate --------------------------------------------
    estimate = routing.output_token_estimate
    if estimate.default_output_tokens > estimate.max_output_tokens_bound:
        error(
            "routing.output_token_estimate",
            "OUTPUT_ESTIMATE_INCONSISTENT",
            "default_output_tokens must not exceed max_output_tokens_bound",
        )

    # --- timeout budget: connect < first byte <= deadline ------------------
    reliability = document.reliability
    if not reliability.timeout_connect_ms < reliability.timeout_first_byte_ms:
        error("reliability", "TIMEOUTS_INCONSISTENT", "timeout_connect_ms must be < first byte")
    if not reliability.timeout_first_byte_ms <= constraints.deadline_ms:
        error(
            "reliability", "TIMEOUTS_INCONSISTENT", "timeout_first_byte_ms must be <= deadline_ms"
        )

    # --- quality gates -----------------------------------------------------
    classes_seen: set[str] = set()
    for index, gate in enumerate(constraints.quality_gates):
        path = f"constraints.quality_gates.{index}"
        if gate.task_class in classes_seen:
            error(path, "DUPLICATE_GATE", f"more than one gate for task class {gate.task_class!r}")
        classes_seen.add(gate.task_class)

        if gate.quality_basis == "lower_bound":
            needed = samples_to_reach(float(gate.min_pass_rate))
            if needed is None:
                error(
                    path,
                    "GATE_UNREACHABLE",
                    "no number of samples puts the lower bound at a min_pass_rate of 1",
                )
            elif gate.min_samples < needed:
                warn(
                    path,
                    "GATE_NEEDS_MORE_SAMPLES",
                    f"even a perfect score needs {needed} samples for its lower bound to "
                    "reach min_pass_rate",
                )

        if context.task_classes is not None and gate.task_class not in (
            context.task_classes | {"general"}
        ):
            error(path, "UNKNOWN_TASK_CLASS", f"task class {gate.task_class!r} is not whitelisted")
        if context.evaluation_sets is not None:
            evaluation_set = context.evaluation_sets.get(gate.evaluation_set)
            if evaluation_set is None:
                error(
                    path,
                    "UNKNOWN_EVALUATION_SET",
                    "the evaluation set does not exist in this project",
                )
            else:
                if evaluation_set.scoring_method not in SUPPORTED_SCORING_METHODS:
                    error(
                        path, "UNSUPPORTED_SCORING", "the set's scoring method is not deterministic"
                    )
                if evaluation_set.task_class != gate.task_class:
                    error(
                        path, "EVALUATION_SET_TASK_CLASS", "the set is for a different task class"
                    )
        passing = context.passing_aliases.get(gate.evaluation_set)
        if passing is not None and not (passing & set(pool)):
            warn(path, "NO_ALIAS_PASSES_GATE", "no allowed alias currently passes this gate")

    # --- what the pool refers to -------------------------------------------
    if context.known_aliases is not None:
        for alias in pool:
            if alias not in context.known_aliases:
                error("routing.allowed_model_aliases", "UNKNOWN_ALIAS", f"unknown alias {alias!r}")
    if context.provider_by_alias is not None and constraints.provider_allowlist:
        allowed = set(constraints.provider_allowlist)
        if not any(context.provider_by_alias.get(alias) in allowed for alias in pool):
            error(
                "constraints.provider_allowlist",
                "NO_ELIGIBLE_PROVIDER",
                "no alias in the pool belongs to an allowed provider",
            )
    if context.region_by_alias is not None and constraints.allowed_regions:
        allowed_regions = set(constraints.allowed_regions)
        if not any(context.region_by_alias.get(alias) in allowed_regions for alias in pool):
            warn(
                "constraints.allowed_regions",
                "NO_ALIAS_IN_ALLOWED_REGION",
                "no alias in the pool is in an allowed region",
            )

    return ValidationReport(errors=tuple(errors), warnings=tuple(warnings))


def parse_and_validate(
    raw: Any, context: PolicyContext | None = None
) -> tuple[PolicyDocument | None, ValidationReport]:
    document, shape = parse_policy(raw)
    if document is None:
        return None, shape
    return document, validate_policy(document, context)
