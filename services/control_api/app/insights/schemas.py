"""What Insights returns. Every number here is read from a persisted record.

Provenance is part of the contract, not a footnote: money says whether it was
calculated from reported usage or charged at an upper bound, latency is measured
by the gateway, and anything the router predicted is labelled an estimate.
"""

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

RequestOrigin = Literal["api", "lab", "shadow"]
RequestStatus = Literal[
    "in_progress", "succeeded", "failed", "rejected", "interrupted", "cancelled"
]
REQUEST_STATUSES: tuple[RequestStatus, ...] = (
    "in_progress",
    "succeeded",
    "failed",
    "rejected",
    "interrupted",
    "cancelled",
)
UsageGrouping = Literal["project", "model", "provider", "task_class", "key", "day"]
SortField = Literal["started_at", "duration_ms", "cost_usd"]
SortOrder = Literal["asc", "desc"]
WindowBasis = Literal["request_started_at", "shadow_decision_created_at", "live_shadow_created_at"]


class InsightsWindow(BaseModel):
    """``[since, until)`` in UTC, and which timestamp places a record in it."""

    since: datetime
    until: datetime
    basis: WindowBasis


# --- names for identifiers ------------------------------------------------------------------
# Records keep ids; a name is null when the thing it named has since been deleted.


class ProjectRef(BaseModel):
    id: UUID
    name: str | None


class DeploymentRef(BaseModel):
    id: UUID
    name: str | None
    model_id: str | None


class KeyRef(BaseModel):
    id: UUID
    name: str | None
    prefix: str | None


class PolicyRef(BaseModel):
    """A policy version: the name and number the request was routed under."""

    id: UUID
    name: str | None
    version: int | None


class CodeCount(BaseModel):
    code: str
    count: int


class RateInterval(BaseModel):
    """A 95% interval, in the unit of the number it belongs to."""

    lower: float
    upper: float


# --- measures ---------------------------------------------------------------------------------


class LatencyStat(BaseModel):
    """Exact nearest-rank percentiles over every sample, in milliseconds."""

    samples: int
    p50_ms: int | None
    p95_ms: int | None
    provenance: Literal["measured"] = "measured"


class SpendTotals(BaseModel):
    """Cost observations of the attempts counted, split by how they were arrived at.

    ``calculated_usd`` is reported usage priced with the deployment's rate card;
    ``upper_bound_usd`` was charged because usage was not reported (uncertain:
    the true cost is at most this). ``total_usd`` is their sum.
    """

    currency: Literal["USD"] = "USD"
    total_usd: str
    calculated_usd: str
    upper_bound_usd: str
    attempts_costed: int
    attempts_uncertain: int


class TokenTotals(BaseModel):
    """Usage observations: as reported by the provider, or the gateway's upper bound."""

    input_reported: int
    output_reported: int
    attempts_reported: int
    input_upper_bound: int
    output_upper_bound: int
    attempts_upper_bound: int


# --- overview -------------------------------------------------------------------------------


class RequestCounts(BaseModel):
    total: int
    # Every status, zeros included.
    by_status: dict[str, int]
    streamed: int
    # succeeded / (total - in_progress), one decimal; null when none has finished.
    success_rate_percent: str | None


class AttemptCounts(BaseModel):
    # Upstream calls made (skipped targets excluded), and of those...
    sent: int
    initial: int
    retries: int
    fallbacks: int
    # ...targets passed over without a call, with the reason.
    skipped: int
    requests_with_retry: int
    requests_with_fallback: int
    skipped_by_reason: list[CodeCount]
    # Calls that failed or were interrupted, by the gateway's error type.
    failed_by_error: list[CodeCount]


class OverviewLatency(BaseModel):
    # Whole-request duration of succeeded requests (retries and fallbacks included).
    request_duration: LatencyStat
    # Time to the upstream's first byte, over calls that got one.
    upstream_first_byte: LatencyStat


class ServedBy(BaseModel):
    """Requests whose successful attempt went to this deployment through this alias."""

    alias: str
    provider: str
    deployment: DeploymentRef | None
    requests: int


class DecisionCoverage(BaseModel):
    """How many application requests have their routing decision recorded.

    A decision is written with its request (ADR 0034); requests from before that could
    lose theirs under load. Counts application requests (origin ``api``) in the window
    that started more than ``settle_seconds`` ago, and how many of them have a recorded
    decision. Tenax Lab's calls are not counted: a Lab run keeps its decisions with the
    run, and a playground call names its deployment and has none.
    """

    requests: int
    recorded: int
    missing: int
    settle_seconds: int


AlertCode = Literal[
    "BUDGET_EXHAUSTED",
    "BUDGET_ALERT",
    "UNCERTAIN_SPEND",
    "RESERVATIONS_EXPIRED",
    "CIRCUIT_OPEN_SKIPS",
    "DECISIONS_NOT_RECORDED",
    "REQUESTS_STUCK",
]


class InsightsAlert(BaseModel):
    """A condition read from the records. Fixed codes; no threshold is invented here."""

    code: AlertCode
    severity: Literal["critical", "warning", "info"]
    message: str
    count: int | None = None
    project: ProjectRef | None = None


class OverviewOut(BaseModel):
    window: InsightsWindow
    project_id: UUID | None
    generated_at: datetime
    requests: RequestCounts
    attempts: AttemptCounts
    latency: OverviewLatency
    # Null for callers without spend.read.
    spend: SpendTotals | None
    tokens: TokenTotals | None
    served_by: list[ServedBy]
    decisions: DecisionCoverage
    alerts: list[InsightsAlert]


# --- usage and cost ---------------------------------------------------------------------------


class UsageGroup(BaseModel):
    """One row of a breakdown.

    ``key`` identifies the group (an id, a name or a date); ``label`` is what to
    show; ``detail`` adds context such as a deployment's model id or a key prefix.
    For ``model`` and ``provider`` an attempt is counted where it was sent, so a
    request that fell back appears under both deployments.
    """

    key: str
    label: str
    detail: str | None
    requests: int
    attempts: int
    spend: SpendTotals
    tokens: TokenTotals
    # Calls with usage but no cost: the deployment had no rate card.
    unpriced_attempts: int


class UsageTotals(BaseModel):
    requests: int
    attempts: int
    spend: SpendTotals
    tokens: TokenTotals
    unpriced_attempts: int


class UsageReport(BaseModel):
    window: InsightsWindow
    project_id: UUID | None
    group_by: UsageGrouping
    data: list[UsageGroup]
    limit: int
    offset: int
    total: int
    totals: UsageTotals


# --- latency and reliability ------------------------------------------------------------------


class LatencyPoint(BaseModel):
    bucket_start: datetime
    requests: int
    by_status: dict[str, int]
    with_fallback: int
    request_duration: LatencyStat
    upstream_first_byte: LatencyStat


class DeploymentReliability(BaseModel):
    """Every attempt made to one deployment through one alias."""

    alias: str
    provider: str
    deployment: DeploymentRef | None
    sent: int
    succeeded: int
    failed: int
    interrupted: int
    cancelled: int
    skipped: int
    # succeeded / sent, one decimal; null when nothing was sent.
    success_rate_percent: str | None
    errors: list[CodeCount]
    skips: list[CodeCount]
    first_byte: LatencyStat
    # Duration of the calls that succeeded.
    duration: LatencyStat


class RequestOutcome(BaseModel):
    """Finished requests that did not succeed, by status and the error code returned."""

    status: RequestStatus
    error_code: str | None
    count: int


class LatencyReport(BaseModel):
    window: InsightsWindow
    project_id: UUID | None
    bucket: Literal["hour", "day"]
    series: list[LatencyPoint]
    deployments: list[DeploymentReliability]
    request_outcomes: list[RequestOutcome]


# --- observe mode -----------------------------------------------------------------------------


class RoutePair(BaseModel):
    """How often the active policy chose ``served_alias`` while the shadow chose
    ``shadow_alias``."""

    served_alias: str | None
    shadow_alias: str | None
    agrees: bool
    count: int


class ShadowVersionCount(BaseModel):
    policy: PolicyRef
    count: int


class EstimateSide(BaseModel):
    estimated_cost_usd: str | None
    predicted_latency_p50_ms: int | None
    predicted_latency_p95_ms: int | None


class EstimatedDifference(BaseModel):
    """Router estimates for both routes of the same requests, as of decision time.

    Not measured savings: the shadow route was never executed and its output quality
    was not observed (SPEC.md 7.10).
    """

    provenance: Literal["estimated"] = "estimated"
    # Pairs with an estimate on both sides, among the newest ``sample_limit``.
    cost_pairs: int
    latency_pairs: int
    sample_limit: int
    sampled: bool
    served: EstimateSide
    shadow: EstimateSide
    # shadow minus served; negative means the shadow route was estimated cheaper.
    cost_difference_usd: str | None
    cost_difference_percent: str | None
    methodology: str


class ObserveModeReport(BaseModel):
    window: InsightsWindow
    project: ProjectRef
    active_policy: PolicyRef | None
    # The project's shadow policy now; the decisions counted may name earlier ones.
    shadow_policy: PolicyRef | None
    shadow_decisions: int
    by_shadow_version: list[ShadowVersionCount]
    # Decisions where both policies chose something.
    compared: int
    agreed: int
    agreement_percent: str | None
    pairs: list[RoutePair]
    # Null for callers without spend.read, or when nothing was recorded.
    estimates: EstimatedDifference | None


class LiveShadowFailures(BaseModel):
    """Both routes of the same requests: which failed. Differences are shadow minus served."""

    pairs: int
    served_failed: int
    shadow_failed: int
    only_served_failed: int
    only_shadow_failed: int
    rate_difference: float | None
    rate_difference_interval: RateInterval | None
    p_value: float | None = Field(
        description="McNemar's exact test on the pairs where only one route failed"
    )
    shadow_codes: list[CodeCount]


class LiveShadowLatency(BaseModel):
    """From dispatch to the response, or to a stream's first chunk, on both sides."""

    pairs: int
    served_median_ms: float | None
    shadow_median_ms: float | None
    # The median of the per-request differences, shadow minus served.
    median_difference_ms: float | None
    median_difference_interval: RateInterval | None = Field(description="Null below six pairs")


class LiveShadowCost(BaseModel):
    pairs: int
    served_usd: str
    shadow_usd: str
    difference_usd: str
    # Pairs where at least one side is an upper bound, not a reported cost.
    uncertain_pairs: int
    spent_usd: str = Field(description="What the shadow calls themselves cost")


class LiveShadowAnswers(BaseModel):
    """Whether the two answers were the same text. Agreement, never quality."""

    compared: int = Field(description="Non-streaming pairs that both succeeded")
    matched: int
    agreement: float | None
    agreement_interval: RateInterval | None


class LiveShadowRoute(BaseModel):
    served_alias: str | None
    shadow_alias: str | None
    pairs: int
    shadow_failed: int


class LiveShadowReport(BaseModel):
    """Measured on both sides: sampled requests whose shadow choice was also called."""

    provenance: Literal["measured"] = "measured"
    window: InsightsWindow
    project: ProjectRef
    # The version compared. Null when the project has no shadow policy and none was named.
    shadow_policy: PolicyRef | None
    confidence: float
    # The newest pairs only, at most this many.
    sample_limit: int
    truncated: bool
    sampled: int = Field(description="Sampled requests whose routes differed")
    called: int
    skipped: list[CodeCount] = Field(description="Why no call was made")
    failures: LiveShadowFailures
    latency: LiveShadowLatency
    cost: LiveShadowCost | None = Field(description="Null without `spend.read`")
    answers: LiveShadowAnswers
    routes: list[LiveShadowRoute]
    caveats: list[str]


class ReliabilityCalibration(BaseModel):
    """The declared reliability against first attempts that ended."""

    predicted: float | None
    observed: float
    succeeded: int
    samples: int
    interval: RateInterval
    # Whether the prediction lies inside the interval. Null without a prediction.
    consistent: bool | None


class LatencyCalibration(BaseModel):
    pairs: int
    predicted_median_ms: float | None
    observed_median_ms: float | None
    # The median of observed minus predicted, request by request.
    median_difference_ms: float | None
    median_difference_interval: RateInterval | None = Field(description="Null below six pairs")
    consistent: bool | None = Field(description="Whether the interval includes no difference")


class CostCalibration(BaseModel):
    pairs: int
    estimated_usd: str
    calculated_usd: str
    ratio: str | None = Field(description="Calculated over estimated; 1.00 is a perfect estimate")


class DeploymentCalibration(BaseModel):
    alias: str
    deployment: DeploymentRef | None
    requests: int
    reliability: ReliabilityCalibration
    latency: LatencyCalibration
    cost: CostCalibration | None = Field(description="Null without `spend.read`")


class CalibrationReport(BaseModel):
    """What routing believed of the deployments it chose, against what then happened."""

    provenance: Literal["measured"] = "measured"
    window: InsightsWindow
    project: ProjectRef
    confidence: float
    # The newest requests only, at most this many.
    sample_limit: int
    truncated: bool
    requests: int
    deployments: list[DeploymentCalibration]
    caveats: list[str]


# --- requests and traces ----------------------------------------------------------------------


class CanaryRef(BaseModel):
    """The canary a request was part of, and which version of the policy served it."""

    id: UUID
    arm: Literal["baseline", "candidate"]


class RequestSummary(BaseModel):
    request_id: str = Field(description="The gateway's req_... id, as the client saw it")
    route_id: str = Field(description="The rt_... id of the routing decision")
    project: ProjectRef
    # Null when not recorded, or when the caller cannot read keys (see keys_visible).
    key: KeyRef | None
    started_at: datetime
    ended_at: datetime | None
    duration_ms: int | None
    task_class: str
    requested_model: str
    streamed: bool
    origin: RequestOrigin = Field(
        description="api: an application's call; lab: a call Tenax Lab made (live benchmark, "
        "evaluation run or playground); shadow: an approved live shadow call"
    )
    canary: CanaryRef | None = Field(description="Null outside a canary")
    status: RequestStatus
    error_code: str | None
    served_alias: str | None
    served_deployment: DeploymentRef | None
    served_provider: str | None
    policy: PolicyRef | None
    attempts_sent: int
    retries: int
    fallbacks: int
    skipped: int
    # Sum of the attempts' cost observations; uncertain when any was an upper bound.
    cost_usd: str | None
    cost_uncertain: bool
    decision_recorded: bool


class RequestList(BaseModel):
    window: InsightsWindow
    data: list[RequestSummary]
    limit: int
    offset: int
    total: int
    sort: SortField
    order: SortOrder
    keys_visible: bool
    spend_visible: bool


class UsageOut(BaseModel):
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    source: str
    confidence: Literal["reported", "upper_bound"]


class RateCardRef(BaseModel):
    id: UUID
    input_per_million: str | None
    output_per_million: str | None
    source: str | None
    verified: bool | None
    valid_from: date | None


class CostOut(BaseModel):
    amount_usd: str
    currency: Literal["USD"] = "USD"
    source: str
    uncertain: bool
    # The rate card version the amount was calculated with; null for an upper bound.
    rate_card: RateCardRef | None


class AttemptOut(BaseModel):
    ordinal: int
    kind: Literal["initial", "retry", "fallback"]
    outcome: Literal["succeeded", "failed", "interrupted", "cancelled", "skipped"]
    alias: str
    provider: str
    deployment: DeploymentRef | None
    response_status: int | None
    error_type: str | None
    usage_status: Literal["reported", "uncertain", "none"]
    started_at: datetime
    ended_at: datetime | None
    # Milliseconds from the request's start to this attempt's start.
    offset_ms: int
    first_byte_ms: int | None
    duration_ms: int | None
    usage: UsageOut | None
    cost: CostOut | None


class AttemptList(BaseModel):
    request_id: str
    data: list[AttemptOut]


class ReservationOut(BaseModel):
    attempt_ordinal: int
    state: Literal["reserved", "settled", "expired"]
    reserved_usd: str
    settled_usd: str | None
    created_at: datetime
    expires_at: datetime
    settled_at: datetime | None


# The explanation is stored as the engine wrote it (schema versions 1 and 2). These
# models read it back field by field; a field a later schema adds is not shown here
# until this API is changed to show it.


class _Stored(BaseModel):
    model_config = ConfigDict(extra="ignore")


class TokenEstimateOut(_Stored):
    tokens: int | None = None
    source: str | None = None


class QualityIntervalOut(_Stored):
    confidence: float | None = None
    lower: float
    upper: float


class QualityOut(_Stored):
    """A quality prior and what it rests on (explanation schema 4; earlier ones lack it)."""

    value: float | None = None
    source: str | None = None
    samples: int | None = None
    interval: QualityIntervalOut | None = None
    evaluation_set: str | None = None
    evaluation_set_version: int | None = None
    capability_version: int | None = None
    evaluated_at: datetime | None = None
    # What a weighted policy scored: the pass rate, or its lower bound.
    scored: float | None = None


class PriceOut(_Stored):
    source: str | None = None
    verified: bool | None = None


class CandidateOut(_Stored):
    deployment: str = Field(description="The alias that was evaluated")
    provider: str | None = None
    eligible: bool
    reasons: list[str] = []
    warnings: list[str] = []
    estimated_cost_usd: str | None = None
    reservation_cost_usd: str | None = None
    output_tokens: TokenEstimateOut | None = None
    reservation_output_tokens: TokenEstimateOut | None = None
    predicted_latency_ms: int | None = None
    reliability: float | None = None
    quality: QualityOut | None = None
    price: PriceOut | None = None
    utilities: dict[str, float] | None = None
    score: float | None = None
    contributions: dict[str, float] | None = None


class FlipConditionOut(_Stored):
    objective: str
    achievable: bool
    runner_up_needs: dict[str, Any] | None = None
    reason: str | None = None


class MarginOut(_Stored):
    runner_up_deployment: str
    score_margin: float | None = None
    compared: dict[str, Any] | None = None
    flip_conditions: list[FlipConditionOut] = []
    quality_intervals_overlap: bool | None = Field(
        default=None,
        description="True when the evidence is too thin to say which of the two is better",
    )


class DecisionOut(BaseModel):
    route_id: str
    recorded_at: datetime
    schema_version: int
    policy: PolicyRef | None
    strategy: str
    task_class: str
    selected_alias: str | None
    selected_deployment: DeploymentRef | None
    selection_reason: str
    # Eligible aliases, best first: the order fallback follows.
    ranking: list[str]
    input_tokens: TokenEstimateOut | None
    candidates: list[CandidateOut]
    selected_score: float | None
    # The gap to the runner-up. Not a confidence or a probability.
    margin: MarginOut | None
    quality_weight_disabled: bool
    budget_remaining_usd: str | None
    evaluation_ms: str


class ShadowDecisionOut(BaseModel):
    recorded_at: datetime
    policy: PolicyRef | None
    would_select_alias: str | None
    would_select_deployment: DeploymentRef | None
    # What the active policy chose for the same request.
    served_alias: str | None
    agrees: bool
    estimated_cost_usd: str | None
    predicted_latency_ms: int | None
    provenance: Literal["estimated"] = "estimated"
    selection_reason: str | None
    candidates: list[CandidateOut]
    margin: MarginOut | None


class DecisionView(BaseModel):
    request_id: str
    # False when the decision was dropped under load (it is recorded off the
    # response path) or the request has none.
    recorded: bool
    decision: DecisionOut | None
    shadow: ShadowDecisionOut | None


class RequestTrace(BaseModel):
    request: RequestSummary
    attempts: list[AttemptOut]
    reservations: list[ReservationOut]
    decision: DecisionOut | None
    shadow: ShadowDecisionOut | None
    keys_visible: bool
    # Whether cost and reservations are shown (spend.read).
    spend_visible: bool
