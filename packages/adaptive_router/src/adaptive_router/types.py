"""What the routing engine is given.

Everything here is plain immutable data. The engine never reads a clock, a
database or the network: the caller captures one snapshot (candidates, quality
results, token statistics, "now") and the decision is a pure function of it.
That is what makes a decision reproducible, and a shadow decision comparable to
the served one (SPEC.md section 7.10).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from adaptive_router.policies import PolicyDocument

USD = "USD"


@dataclass(frozen=True, slots=True)
class CapabilityProfile:
    """What a deployment is verified to support. Anything undeclared is False/unknown."""

    chat: bool = False
    streaming: bool = False
    system_messages: bool = False
    developer_role: bool = False
    max_output_tokens: int | None = None
    context_window: int | None = None


@dataclass(frozen=True, slots=True)
class RateCard:
    """Versioned prices (SPEC.md section 7.4). ``verified`` is False for declared values."""

    currency: str
    input_per_million: Decimal
    output_per_million: Decimal
    source: str  # "provider_list_price", "admin_declared", ...
    verified: bool
    effective_from: date | None = None


@dataclass(frozen=True, slots=True)
class LatencyPrior:
    """A prior, not a measurement: predicted duration = ttfb + per_token * output_tokens."""

    ttfb_ms: int
    ms_per_output_token: Decimal
    source: str
    verified: bool


@dataclass(frozen=True, slots=True)
class Candidate:
    """One deployment as the router sees it."""

    alias: str
    provider: str
    capabilities: CapabilityProfile
    capability_version: int = 1
    enabled: bool = True
    region: str | None = None
    region_verified: bool = False
    rate_card: RateCard | None = None
    latency: LatencyPrior | None = None
    # Prior probability of a successful call, in [0, 1].
    reliability: float | None = None
    # The deployment's circuit breaker is open and still cooling down (SPEC.md
    # section 8.3). A half-open circuit is not open: it may take a bounded probe.
    circuit_open: bool = False


@dataclass(frozen=True, slots=True)
class EvaluationSetInfo:
    """The current version of a labelled example set (SPEC.md section 7.8)."""

    name: str
    version: int
    task_class: str
    scoring_method: str


@dataclass(frozen=True, slots=True)
class QualityResult:
    """One evaluation run: valid only for the set and deployment versions it ran on."""

    evaluation_set: str
    evaluation_set_version: int
    deployment_alias: str
    capability_version: int
    sample_count: int
    pass_rate: Decimal
    evaluated_at: datetime


@dataclass(frozen=True, slots=True)
class TokenStat:
    sample_count: int
    average: float


@dataclass(frozen=True, slots=True)
class OutputTokenStats:
    """Observed output length for one project and task class (SPEC.md section 7.4)."""

    by_deployment: Mapping[str, TokenStat] = field(default_factory=dict)
    task_class: TokenStat | None = None


@dataclass(frozen=True, slots=True)
class RoutingRequest:
    """The features of a request that routing depends on. Never its content."""

    task_class: str
    input_chars: int
    needs_streaming: bool = False
    roles: frozenset[str] = frozenset({"user"})
    max_tokens: int | None = None
    # Set when the client named a catalog alias instead of tenax/auto.
    explicit_alias: str | None = None
    now: datetime = datetime.min


@dataclass(frozen=True, slots=True)
class RoutingInputs:
    request: RoutingRequest
    policy: PolicyDocument
    candidates: Mapping[str, Candidate]
    evaluation_sets: Mapping[str, EvaluationSetInfo] = field(default_factory=dict)
    quality_results: tuple[QualityResult, ...] = ()
    output_stats: OutputTokenStats = field(default_factory=OutputTokenStats)
    # What the tightest of the project's hard budgets has left in its current period
    # (limit minus settled spend minus open reservations), or None when no hard
    # budget applies. A candidate whose reservation exceeds it is ineligible. The
    # atomic check is the reservation itself; this is the decision-time view.
    budget_remaining_usd: Decimal | None = None
