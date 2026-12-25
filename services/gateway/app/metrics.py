"""Prometheus metrics for the gateway (SPEC.md section 16.1, ADR 0033).

One registry per application, so tests can build as many gateways as they like.
The metrics are served on the internal listener only (``/metrics``), never on the
port applications call.

Labels come from fixed vocabularies, never from tenants. A policy name, a task
class, a key, a request id or an e-mail address is tenant data with no bound on
its values, so none of them is a label: ``strategy`` stands in for the policy (the
five strategies, and ``explicit``), and a task class outside the five built-in ones is ``other``.
Deployment ids label the circuit-breaker gauge, as section 16.1 lists them; they
are opaque internal identifiers, bounded by the number of deployments configured.
"""

from collections.abc import Callable, Iterable
from decimal import Decimal

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
)
from prometheus_client.core import CounterMetricFamily, Metric
from prometheus_client.registry import Collector

# No `_created` series: they double the exposition and nothing here reads them.
disable_created_metrics()  # type: ignore[no-untyped-call]

# The task classes every project starts with; anything else a project adds is "other".
_BUILT_IN_TASK_CLASSES = frozenset({"general", "classify", "summarize", "extract", "code"})
# The policy strategies (adaptive_router.policies), plus "explicit": the caller named
# the alias, so there was no routing choice.
_STRATEGIES = frozenset(
    {
        "fixed",
        "priority",
        "lowest_estimated_cost",
        "lowest_predicted_latency",
        "weighted",
        "explicit",
    }
)
# Common vendor labels. The label is free text in a catalog, so anything else is "other".
_PROVIDERS = frozenset({"openai", "anthropic", "ollama", "local", "mock", "vllm", "llamacpp"})

# Routing is pure computation: sub-millisecond to tens of milliseconds.
_ROUTING_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25)
# Gateway overhead: what the gateway adds around the upstream call.
_OVERHEAD_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0)
# Upstream time: tens of milliseconds to the longest stream.
_UPSTREAM_BUCKETS = (0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 60.0, 120.0)

# tenax_provider_circuit_state values.
CIRCUIT_CLOSED = 0
CIRCUIT_OPEN = 1
CIRCUIT_HALF_OPEN = 2


def task_class_label(task_class: str | None) -> str:
    if task_class is None:
        return "none"
    return task_class if task_class in _BUILT_IN_TASK_CLASSES else "other"


def strategy_label(strategy: str | None) -> str:
    if strategy is None:
        return "none"
    return strategy if strategy in _STRATEGIES else "other"


def provider_label(provider: str | None) -> str:
    """The vendor label of a deployment. Free text in the catalog, so bounded here."""
    if provider is None:
        return "none"
    return provider if provider in _PROVIDERS else "other"


def code_label(code: str | None) -> str:
    """An error code or outcome: upper-snake vocabulary, lower-cased, length-bounded."""
    if not code:
        return "none"
    cleaned = "".join(ch for ch in code.lower() if ch.isalnum() or ch == "_")
    return cleaned[:40] or "none"


class _DroppedEvents(Collector):
    """Reads the decision recorder's drop count when Prometheus scrapes."""

    def __init__(self, read: Callable[[], int]) -> None:
        self._read = read

    def collect(self) -> Iterable[Metric]:
        family = CounterMetricFamily(
            "tenax_telemetry_events_dropped",
            "Off-path telemetry items (shadow decisions, output observations, key "
            "last-use) dropped because the bounded queue was full.",
        )
        family.add_metric([], self._read())
        yield family


class GatewayMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        r = self.registry
        self.requests = Counter(
            "tenax_requests",
            "Governed requests (a routing decision was made), by outcome.",
            ["status", "strategy", "task_class"],
            registry=r,
        )
        self.refused = Counter(
            "tenax_requests_refused",
            "Requests refused before a routing decision (authentication, validation, a "
            "key's own limit, unknown alias or policy, routing state unavailable), by code.",
            ["code"],
            registry=r,
        )
        self.routing_seconds = Histogram(
            "tenax_gateway_routing_seconds",
            "Time AdaptiveRouter spent deciding (candidate filtering, scoring, explanation).",
            buckets=_ROUTING_BUCKETS,
            registry=r,
        )
        self.overhead_seconds = Histogram(
            "tenax_gateway_overhead_seconds",
            "Gateway time around the upstream call for requests served on their first "
            "attempt: receipt to response handed back, minus the upstream's time to the "
            "response (non-streaming) or to the first chunk (streaming).",
            ["stream"],
            buckets=_OVERHEAD_BUCKETS,
            registry=r,
        )
        self.attempts = Counter(
            "tenax_upstream_attempts",
            "Upstream attempts, made or skipped, by provider and error class "
            "(`none` when it succeeded).",
            ["provider", "error_class"],
            registry=r,
        )
        self.first_token_seconds = Histogram(
            "tenax_upstream_first_token_seconds",
            "Time from dispatch to the upstream's response (non-streaming) or first chunk.",
            ["provider"],
            buckets=_UPSTREAM_BUCKETS,
            registry=r,
        )
        self.upstream_seconds = Histogram(
            "tenax_upstream_duration_seconds",
            "Duration of each dispatched upstream attempt, to its end.",
            ["provider"],
            buckets=_UPSTREAM_BUCKETS,
            registry=r,
        )
        self.stream_interruptions = Counter(
            "tenax_stream_interruptions",
            "Streams that ended without [DONE] after they began (not client disconnects).",
            ["provider"],
            registry=r,
        )
        self.fallbacks = Counter(
            "tenax_fallbacks",
            "Attempts sent to another eligible alias before the first byte, by what made "
            "the previous one fail or be skipped.",
            ["reason"],
            registry=r,
        )
        self.circuit_state = Gauge(
            "tenax_provider_circuit_state",
            "Circuit breaker state as last seen by this instance: 0 closed, 1 open, 2 half open.",
            ["deployment_id"],
            registry=r,
        )
        self.budget_rejections = Counter(
            "tenax_budget_rejections",
            "Attempts refused for spend: `project` (a hard budget) or `request` (the "
            "policy's per-request cost cap).",
            ["scope"],
            registry=r,
        )
        self.rate_limit_rejections = Counter(
            "tenax_rate_limit_rejections",
            "Refusals by rate or concurrency limits: `key` (the virtual key's own "
            "limits) or `deployment` (its rate cap or concurrency ceiling).",
            ["scope"],
            registry=r,
        )
        self.live_shadow = Counter(
            "tenax_live_shadow_samples",
            "Requests sampled for an approved live shadow call, by outcome: `succeeded`, "
            "`failed`, `skipped` (a rule refused the call) or `dropped` (the queue was full).",
            ["outcome"],
            registry=r,
        )
        self.estimated_cost = Counter(
            "tenax_estimated_upstream_cost",
            "Upstream cost charged at an upper bound because usage was not reported.",
            ["currency"],
            registry=r,
        )
        self.calculated_cost = Counter(
            "tenax_calculated_upstream_cost",
            "Upstream cost calculated from provider-reported usage and the rate card.",
            ["currency"],
            registry=r,
        )

    def watch_dropped(self, read: Callable[[], int]) -> None:
        self.registry.register(_DroppedEvents(read))

    def add_cost(self, amount_usd: Decimal, *, uncertain: bool) -> None:
        target = self.estimated_cost if uncertain else self.calculated_cost
        target.labels(currency="USD").inc(float(amount_usd))
