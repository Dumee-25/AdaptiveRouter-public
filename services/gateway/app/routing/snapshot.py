"""What one routing decision is computed from, captured once.

The snapshot is immutable. The served decision and the shadow decision (observe
mode, SPEC.md section 7.10) are both computed from the same one, so the two are
comparable and neither depends on when it happened to be evaluated.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from adaptive_router import (
    EvaluationSetInfo,
    OutputTokenStats,
    PolicyDocument,
    QualityResult,
)


@dataclass(frozen=True, slots=True)
class PolicyRef:
    """Which immutable policy version a decision used (SPEC.md section 9.1)."""

    policy_id: UUID
    version_id: UUID
    name: str
    version: int
    document_hash: str


@dataclass(frozen=True, slots=True)
class LoadedPolicy:
    ref: PolicyRef
    document: PolicyDocument


@dataclass(frozen=True, slots=True)
class RoutingSnapshot:
    # None when the named policy, or the project's default, has no active version.
    served: LoadedPolicy | None
    # The project's shadow policy version, if observe mode is set up.
    shadow: LoadedPolicy | None
    evaluation_sets: Mapping[str, EvaluationSetInfo] = field(default_factory=dict)
    quality_results: tuple[QualityResult, ...] = ()
    output_stats: OutputTokenStats = field(default_factory=OutputTokenStats)
