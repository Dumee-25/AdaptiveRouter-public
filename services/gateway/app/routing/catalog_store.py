"""Building a project's catalog from the control plane's tables (SPEC.md 6.1, 6.4).

The control API validates everything when it is saved. This module does not rely
on that: it re-checks what must never be wrong at the moment of use (the host is
still one the operator approves, the timeouts still make sense), and a row that
fails is not an error for the request. The *candidate* is marked disabled with a
logged reason, so the explanation says ``DEPLOYMENT_DISABLED`` and every other
alias keeps working.

Per alias the deployment used is the first *usable* one by priority (enabled,
its provider account active, endpoint and timeouts valid). If none is usable the
primary is kept, disabled, so a refusal can name it.

Credentials stay sealed here. They are opened in the request handler, for the
one deployment that is about to be called, and nowhere else.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any
from uuid import UUID

from adaptive_router import Candidate, CapabilityProfile, LatencyPrior, RateCard
from tenax_security.egress import EgressError, validate_upstream_url

from app.catalog import Catalog, Governance
from app.providers.base import Capabilities, Deployment

logger = logging.getLogger("tenax.gateway.catalog")

_CAPABILITY_KEYS = ("chat", "streaming", "stream_usage", "system_messages", "developer_role")


@dataclass(frozen=True, slots=True)
class CatalogRules:
    """What the operator allows and the defaults a deployment inherits."""

    allowed_hosts: frozenset[str]
    require_https: bool
    connect_timeout_seconds: float
    first_byte_timeout_seconds: float
    stream_idle_timeout_seconds: float
    request_deadline_seconds: float


@dataclass(frozen=True, slots=True)
class CatalogRow:
    """One (alias, deployment) pair with everything joined on, as a plain value."""

    alias: str
    priority: int
    deployment_id: UUID
    org_id: UUID
    deployment_name: str
    model_id: str
    region: str | None
    region_verified: bool
    enabled: bool
    capability_version: int
    connect_timeout_seconds: float | None
    first_byte_timeout_seconds: float | None
    stream_idle_timeout_seconds: float | None
    request_deadline_seconds: float | None
    latency_prior: Mapping[str, Any] | None
    reliability_prior: float | None
    provider_account_id: UUID
    provider_type: str
    vendor: str
    base_url: str
    provider_status: str
    sealed_credential: bytes | None
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    context_window: int | None = None
    max_output_tokens: int | None = None
    rate_currency: str | None = None
    rate_input_per_million: Decimal | None = None
    rate_output_per_million: Decimal | None = None
    rate_source: str | None = None
    rate_verified: bool = False
    rate_valid_from: date | None = None
    rate_card_id: UUID | None = None
    max_concurrency: int | None = None
    rate_limit_rpm: int | None = None


def _problem(row: CatalogRow, rules: CatalogRules) -> str | None:
    """Why this row cannot be called right now, or None if it can."""
    if not row.enabled:
        return "deployment disabled"
    if row.provider_status != "active":
        return f"provider account is {row.provider_status}"
    try:
        validate_upstream_url(
            row.base_url, allowed_hosts=rules.allowed_hosts, require_https=rules.require_https
        )
    except EgressError as exc:
        return f"endpoint not permitted ({exc})"
    connect, first_byte, _, deadline = _timeouts(row, rules)
    if not connect < first_byte <= deadline:
        return "timeouts must satisfy connect < first byte <= request deadline"
    return None


def _timeouts(row: CatalogRow, rules: CatalogRules) -> tuple[float, float, float, float]:
    return (
        row.connect_timeout_seconds or rules.connect_timeout_seconds,
        row.first_byte_timeout_seconds or rules.first_byte_timeout_seconds,
        row.stream_idle_timeout_seconds or rules.stream_idle_timeout_seconds,
        row.request_deadline_seconds or rules.request_deadline_seconds,
    )


def _latency(prior: Mapping[str, Any] | None) -> LatencyPrior | None:
    if not prior:
        return None
    try:
        return LatencyPrior(
            ttfb_ms=int(prior["ttfb_ms"]),
            ms_per_output_token=Decimal(str(prior["ms_per_output_token"])),
            source=str(prior.get("source", "admin_declared")),
            verified=bool(prior.get("verified", False)),
        )
    except (KeyError, ValueError, TypeError, InvalidOperation):
        logger.warning("a deployment has a latency prior that cannot be read; ignoring it")
        return None


def _assemble(alias: str, row: CatalogRow, rules: CatalogRules) -> tuple[Deployment, Candidate]:
    problem = _problem(row, rules)
    if problem is not None:
        logger.warning("alias %s is not routable: %s", alias, problem)
    connect, first_byte, idle, deadline = _timeouts(row, rules)
    if not connect < first_byte <= deadline:  # never hand an adapter an impossible budget
        connect, first_byte, idle, deadline = (
            rules.connect_timeout_seconds,
            rules.first_byte_timeout_seconds,
            rules.stream_idle_timeout_seconds,
            rules.request_deadline_seconds,
        )
    capabilities = Capabilities(
        **{k: bool(row.capabilities.get(k, False)) for k in _CAPABILITY_KEYS}
    )
    deployment = Deployment(
        alias=alias,
        provider_type=row.provider_type,
        base_url=row.base_url,
        model=row.model_id,
        capabilities=capabilities,
        connect_timeout_seconds=connect,
        first_byte_timeout_seconds=first_byte,
        stream_idle_timeout_seconds=idle,
        request_deadline_seconds=deadline,
        deployment_id=row.deployment_id,
        org_id=row.org_id,
        provider_account_id=row.provider_account_id,
        sealed_credential=row.sealed_credential,
    )
    rate: RateCard | None = None
    if (
        row.rate_currency is not None
        and row.rate_input_per_million is not None
        and row.rate_output_per_million is not None
    ):
        rate = RateCard(
            currency=row.rate_currency,
            input_per_million=row.rate_input_per_million,
            output_per_million=row.rate_output_per_million,
            source=row.rate_source or "admin_declared",
            verified=row.rate_verified,
            effective_from=row.rate_valid_from,
        )
    candidate = Candidate(
        alias=alias,
        provider=row.vendor,
        capabilities=CapabilityProfile(
            chat=capabilities.chat,
            streaming=capabilities.streaming,
            system_messages=capabilities.system_messages,
            developer_role=capabilities.developer_role,
            max_output_tokens=row.max_output_tokens,
            context_window=row.context_window,
        ),
        capability_version=row.capability_version,
        enabled=problem is None,
        region=row.region,
        region_verified=row.region_verified,
        rate_card=rate,
        latency=_latency(row.latency_prior),
        reliability=row.reliability_prior,
    )
    return deployment, candidate


def build_catalog(rows: Sequence[CatalogRow], rules: CatalogRules) -> Catalog:
    by_alias: dict[str, list[CatalogRow]] = {}
    for row in rows:
        by_alias.setdefault(row.alias, []).append(row)

    deployments: list[Deployment] = []
    candidates: dict[str, Candidate] = {}
    governance: dict[str, Governance] = {}
    for alias in sorted(by_alias):
        ordered = sorted(by_alias[alias], key=lambda r: (r.priority, r.deployment_name))
        chosen = next((r for r in ordered if _problem(r, rules) is None), ordered[0])
        deployment, candidate = _assemble(alias, chosen, rules)
        deployments.append(deployment)
        candidates[alias] = candidate
        governance[alias] = Governance(
            max_concurrency=chosen.max_concurrency,
            rate_limit_rpm=chosen.rate_limit_rpm,
            rate_card_id=chosen.rate_card_id,
        )
    # Read-only views: a catalog may be shared by concurrent requests (ADR 0043).
    return Catalog(
        deployments=tuple(deployments),
        candidates=MappingProxyType(candidates),
        governance=MappingProxyType(governance),
    )
