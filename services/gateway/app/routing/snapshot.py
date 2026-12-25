"""What one routing decision is computed from, captured once.

The snapshot is immutable. The served decision and the shadow decision (observe
mode, SPEC.md section 7.10) are both computed from the same one, so the two are
comparable and neither depends on when it happened to be evaluated.

Evidence is keyed by *deployment*, as it is stored: a quality result or an output
average belongs to the model that produced it, not to whichever alias points at
it today. ``RoutingService.inputs`` maps it onto the aliases of the snapshot's
catalog when it builds the engine's inputs.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from adaptive_router import EvaluationSetInfo, PolicyDocument, TokenStat

from app.catalog import Catalog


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
class LoadedCanary:
    """A running canary of the served policy, whose guardrails are being checked."""

    canary_id: UUID
    percent: int
    candidate: LoadedPolicy


@dataclass(frozen=True, slots=True)
class LiveShadowApproval:
    """Permission to call the shadow policy's choice for a sample of requests."""

    config_id: UUID
    sample_percent: int
    daily_limit_usd: Decimal


@dataclass(frozen=True, slots=True)
class QualityRecord:
    """One evaluation result: valid for this set version and this capability version only."""

    evaluation_set: str
    evaluation_set_version: int
    deployment_id: UUID
    capability_version: int
    sample_count: int
    pass_rate: Decimal
    evaluated_at: datetime


@dataclass(frozen=True, slots=True)
class OutputStatsRecord:
    """Observed output length for one project and task class (SPEC.md section 7.4)."""

    by_deployment: Mapping[UUID, TokenStat] = field(default_factory=dict)
    task_class: TokenStat | None = None


@dataclass(frozen=True, slots=True)
class RoutingSnapshot:
    # The project's aliases and what is known of each deployment behind them.
    catalog: Catalog
    # None when the named policy, or the project's default, has no active version.
    served: LoadedPolicy | None
    # The project's shadow policy version, if observe mode is set up.
    shadow: LoadedPolicy | None
    evaluation_sets: Mapping[str, EvaluationSetInfo] = field(default_factory=dict)
    quality_results: tuple[QualityRecord, ...] = ()
    output_stats: OutputStatsRecord = field(default_factory=OutputStatsRecord)
    # What the tightest hard budget has left this period; None when there is none.
    budget_remaining_usd: Decimal | None = None
    # Whether the project has any budget, hard or soft: whether an attempt must reserve.
    budgeted: bool = True
    # Set only while the candidate may be served (see SqlRoutingStore).
    canary: LoadedCanary | None = None
    # Set only while an approval covers exactly the shadow version above (ADR 0048).
    live_shadow: LiveShadowApproval | None = None


@dataclass(frozen=True, slots=True)
class TaskEvidence:
    """What is known for one task class: its evaluation sets, results and output lengths."""

    evaluation_sets: Mapping[str, EvaluationSetInfo] = field(default_factory=dict)
    quality_results: tuple[QualityRecord, ...] = ()
    output_stats: OutputStatsRecord = field(default_factory=OutputStatsRecord)


@dataclass(frozen=True, slots=True)
class LabState:
    """A project's routing state with no policy attached: what Tenax Lab decides from.

    Lab compares policies, so it takes the catalog and the evidence once and applies
    each policy to them (ADR 0030). Circuit state is added by ``RoutingService``.
    """

    catalog: Catalog
    # task class -> evidence
    evidence: Mapping[str, TaskEvidence] = field(default_factory=dict)
    budget_remaining_usd: Decimal | None = None
    budgeted: bool = True
