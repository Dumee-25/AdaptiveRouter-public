"""The deployment catalog: which upstreams the gateway may call, and what is known of them.

Phase 1 and 2 read a JSON file (not YAML, so nothing can deserialize into an
executable object). It is operator configuration, validated at startup: a bad
file stops the gateway from starting rather than failing a request later.
Credentials are never in the file: an entry names an environment variable.

Each entry carries two kinds of facts:

- how to call it (``base_url``, ``model``, timeouts, ``capabilities``), used by
  the provider adapter; and
- what the router may assume about it (``provider``, ``region``, ``rate_card``,
  ``latency_prior``, ``reliability_prior``...), used by AdaptiveRouter.

Everything the router is told is *declared* by the operator and labelled with a
source and a ``verified`` flag, so the explanation can say where a price came
from. A deployment with no rate card or latency prior is never chosen by
``tenax/auto``: with no price or latency the router cannot show it satisfies
the policy's cost and deadline constraints.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from adaptive_router import (
    Candidate,
    CapabilityProfile,
    LatencyPrior,
    RateCard,
)
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError, model_validator
from tenax_security.egress import EgressError, parse_allowed_hosts, validate_upstream_url

from app.providers.base import Capabilities, Deployment
from app.settings import Settings

# Lowercase, no slash: an alias can never collide with the reserved tenax/ namespace.
ALIAS_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"
# The vendor label policies refer to in provider_allowlist.
PROVIDER_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,31}$"
REGION_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,31}$"
SOURCE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,39}$"


class CatalogError(Exception):
    """The catalog file is missing, malformed, or asks for something not permitted."""


class CapabilitiesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat: bool = False
    streaming: bool = False
    stream_usage: bool = False
    system_messages: bool = False
    developer_role: bool = False


class RateCardConfig(BaseModel):
    """Prices per million tokens (SPEC.md section 7.4). Decimal, never float."""

    model_config = ConfigDict(extra="forbid")

    currency: str = Field(pattern=r"^[A-Z]{3}$")
    input_per_million: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    output_per_million: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    # "provider_list_price", "admin_declared"...
    source: str = Field(pattern=SOURCE_PATTERN)
    verified: bool = False
    effective_from: date | None = None


class LatencyPriorConfig(BaseModel):
    """predicted duration = ttfb + ms_per_output_token * output tokens."""

    model_config = ConfigDict(extra="forbid")

    ttfb_ms: int = Field(ge=1, le=600_000)
    ms_per_output_token: Decimal = Field(ge=0, max_digits=12, decimal_places=4)
    source: str = Field(pattern=SOURCE_PATTERN)
    verified: bool = False


class DeploymentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str = Field(pattern=ALIAS_PATTERN)
    provider_type: Literal["openai_compatible"]
    base_url: AnyHttpUrl
    model: str = Field(min_length=1)
    capabilities: CapabilitiesConfig
    # Name of the environment variable holding the upstream credential.
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    connect_timeout_seconds: float | None = Field(default=None, gt=0)
    first_byte_timeout_seconds: float | None = Field(default=None, gt=0)
    stream_idle_timeout_seconds: float | None = Field(default=None, gt=0)
    request_deadline_seconds: float | None = Field(default=None, gt=0)

    # --- what the router may assume (SPEC.md sections 6.1 and 7) -------------------------
    # The vendor, as a policy's provider_allowlist names it. Not the adapter kind.
    provider: str = Field(pattern=PROVIDER_PATTERN)
    # A disabled deployment stays callable by explicit alias but is never routed to.
    enabled: bool = True
    region: str | None = Field(default=None, pattern=REGION_PATTERN)
    # A strict region rule needs a region that is verified, not just declared.
    region_verified: bool = False
    # Bump when the deployment's behaviour changes: quality results are valid only
    # for the capability version they were measured on (SPEC.md section 7.8).
    capability_version: int = Field(default=1, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    context_window: int | None = Field(default=None, ge=1)
    rate_card: RateCardConfig | None = None
    latency_prior: LatencyPriorConfig | None = None
    # Prior probability that a call succeeds, in [0, 1]. Unknown scores as the
    # bottom of the range, not as perfect.
    reliability_prior: float | None = Field(default=None, ge=0, le=1)


class CatalogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployments: list[DeploymentConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_aliases(self) -> "CatalogConfig":
        aliases = [deployment.alias for deployment in self.deployments]
        duplicates = sorted({alias for alias in aliases if aliases.count(alias) > 1})
        if duplicates:
            raise ValueError(f"duplicate aliases: {', '.join(duplicates)}")
        return self


@dataclass(frozen=True, slots=True)
class Catalog:
    deployments: tuple[Deployment, ...]
    # What the router sees of each deployment, by alias. Built from the same
    # entries as ``deployments``, so the two cannot disagree.
    candidates: Mapping[str, Candidate] = field(default_factory=dict)

    def get(self, alias: str) -> Deployment | None:
        for deployment in self.deployments:
            if deployment.alias == alias:
                return deployment
        return None


def _candidate(entry: DeploymentConfig) -> Candidate:
    caps = entry.capabilities
    rate = entry.rate_card
    prior = entry.latency_prior
    return Candidate(
        alias=entry.alias,
        provider=entry.provider,
        capabilities=CapabilityProfile(
            chat=caps.chat,
            streaming=caps.streaming,
            system_messages=caps.system_messages,
            developer_role=caps.developer_role,
            max_output_tokens=entry.max_output_tokens,
            context_window=entry.context_window,
        ),
        capability_version=entry.capability_version,
        enabled=entry.enabled,
        region=entry.region,
        region_verified=entry.region_verified,
        rate_card=None
        if rate is None
        else RateCard(
            currency=rate.currency,
            input_per_million=rate.input_per_million,
            output_per_million=rate.output_per_million,
            source=rate.source,
            verified=rate.verified,
            effective_from=rate.effective_from,
        ),
        latency=None
        if prior is None
        else LatencyPrior(
            ttfb_ms=prior.ttfb_ms,
            ms_per_output_token=prior.ms_per_output_token,
            source=prior.source,
            verified=prior.verified,
        ),
        reliability=entry.reliability_prior,
    )


def build_catalog(
    config: CatalogConfig, *, settings: Settings, environ: Mapping[str, str] | None = None
) -> Catalog:
    environ = os.environ if environ is None else environ
    allowed_hosts = parse_allowed_hosts(settings.upstream_allowed_hosts)

    deployments: list[Deployment] = []
    candidates: dict[str, Candidate] = {}
    for entry in config.deployments:
        url = str(entry.base_url)
        try:
            validate_upstream_url(
                url, allowed_hosts=allowed_hosts, require_https=settings.upstream_require_https
            )
        except EgressError as exc:
            raise CatalogError(f"deployment {entry.alias!r}: {exc}") from exc

        api_key: str | None = None
        if entry.api_key_env is not None:
            api_key = environ.get(entry.api_key_env) or None
            if api_key is None:
                raise CatalogError(
                    f"deployment {entry.alias!r}: environment variable "
                    f"{entry.api_key_env} is not set"
                )

        connect = entry.connect_timeout_seconds or settings.upstream_connect_timeout_seconds
        first_byte = (
            entry.first_byte_timeout_seconds or settings.upstream_first_byte_timeout_seconds
        )
        deadline = entry.request_deadline_seconds or settings.request_deadline_seconds
        # SPEC.md section 9.3: the timeout budget must be consistent. A first-byte
        # allowance longer than the overall deadline could never take effect.
        if not connect < first_byte <= deadline:
            raise CatalogError(
                f"deployment {entry.alias!r}: timeouts must satisfy connect < first byte <= "
                f"request deadline, got {connect} / {first_byte} / {deadline} seconds"
            )

        deployments.append(
            Deployment(
                alias=entry.alias,
                provider_type=entry.provider_type,
                base_url=url,
                model=entry.model,
                capabilities=Capabilities(**entry.capabilities.model_dump()),
                connect_timeout_seconds=connect,
                first_byte_timeout_seconds=first_byte,
                stream_idle_timeout_seconds=entry.stream_idle_timeout_seconds
                or settings.upstream_stream_idle_timeout_seconds,
                request_deadline_seconds=deadline,
                api_key=api_key,
            )
        )
        candidates[entry.alias] = _candidate(entry)

    return Catalog(deployments=tuple(deployments), candidates=candidates)


def load_catalog(
    path: Path, *, settings: Settings, environ: Mapping[str, str] | None = None
) -> Catalog:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CatalogError(f"cannot read the deployment catalog {path}: {exc.strerror}") from exc
    try:
        config = CatalogConfig.model_validate_json(text)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise CatalogError(f"invalid deployment catalog {path}: {problems}") from exc
    return build_catalog(config, settings=settings, environ=environ)
