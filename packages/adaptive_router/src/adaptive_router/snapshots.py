"""A routing snapshot as a document: what a decision is computed from, stored as JSON.

The engine is a pure function of one snapshot (ADR 0014). The gateway builds that
snapshot from the database for every request and throws it away. Tenax Lab needs
to keep one: a benchmark captures the project's catalog and evidence once, stores
the document with the run, and makes every decision of the run from it. Stored,
the snapshot is what makes a report reproducible: the same document, the same
policies and the same seed give the same decisions, today or next year.

The document holds what the engine reads (capabilities, versions, prices, priors,
circuit state, quality evidence, output-length statistics, the budget left) and a
few labels a report needs (deployment name, model, provider type, upstream host).
It never holds a credential, an upstream URL beyond its host, or request content.

Evidence is keyed by *deployment*, as it is stored, and mapped onto the aliases
of the snapshot's catalog when engine inputs are built, exactly as the gateway's
``RoutingService.inputs`` does.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from adaptive_router.policies import PolicyDocument
from adaptive_router.types import (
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

SNAPSHOT_SCHEMA_VERSION: Literal[1] = 1

Count = Annotated[int, Field(ge=0)]


class SnapshotError(Exception):
    """The snapshot cannot answer the question asked of it (for example, a task class
    whose evidence was not captured). Never guessed around: the caller fails."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SnapshotCapabilities(_Model):
    chat: bool = False
    streaming: bool = False
    system_messages: bool = False
    developer_role: bool = False
    max_output_tokens: int | None = None
    context_window: int | None = None


class SnapshotRateCard(_Model):
    currency: str
    input_per_million: Decimal
    output_per_million: Decimal
    source: str
    verified: bool
    effective_from: date | None = None
    # The rate card row (its version), when the snapshot came from the database.
    rate_card_id: str | None = None


class SnapshotLatency(_Model):
    ttfb_ms: Count
    ms_per_output_token: Decimal
    source: str
    verified: bool


class SnapshotDeployment(_Model):
    """One alias of the project's catalog, and the deployment it resolved to."""

    alias: str
    provider: str  # the vendor label policies refer to
    capabilities: SnapshotCapabilities
    capability_version: int = 1
    enabled: bool = True
    circuit_open: bool = False
    region: str | None = None
    region_verified: bool = False
    rate_card: SnapshotRateCard | None = None
    latency: SnapshotLatency | None = None
    reliability: float | None = None
    # Labels for reports; the engine does not read them.
    deployment_id: str | None = None
    deployment_name: str | None = None
    model_id: str | None = None
    provider_type: str | None = None
    host: str | None = None

    def candidate(self) -> Candidate:
        rate = self.rate_card
        latency = self.latency
        return Candidate(
            alias=self.alias,
            provider=self.provider,
            capabilities=CapabilityProfile(**self.capabilities.model_dump()),
            capability_version=self.capability_version,
            enabled=self.enabled,
            region=self.region,
            region_verified=self.region_verified,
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
            if latency is None
            else LatencyPrior(
                ttfb_ms=latency.ttfb_ms,
                ms_per_output_token=latency.ms_per_output_token,
                source=latency.source,
                verified=latency.verified,
            ),
            reliability=self.reliability,
            circuit_open=self.circuit_open,
        )


class SnapshotEvaluationSet(_Model):
    name: str
    version: int
    task_class: str
    scoring_method: str


class SnapshotQualityResult(_Model):
    evaluation_set: str
    evaluation_set_version: int
    deployment_id: str
    capability_version: int
    sample_count: Count
    pass_rate: Decimal
    evaluated_at: datetime


class SnapshotTokenStat(_Model):
    sample_count: Count
    average: float


class SnapshotEvidence(_Model):
    """What is known for one task class: its evaluation sets, results and output lengths."""

    evaluation_sets: list[SnapshotEvaluationSet] = Field(default_factory=list)
    quality_results: list[SnapshotQualityResult] = Field(default_factory=list)
    # deployment id -> observed output length
    output_by_deployment: dict[str, SnapshotTokenStat] = Field(default_factory=dict)
    output_task_class: SnapshotTokenStat | None = None


class RoutingSnapshotDocument(_Model):
    schema_version: Literal[1] = SNAPSHOT_SCHEMA_VERSION
    captured_at: datetime
    deployments: list[SnapshotDeployment]
    # task class -> evidence
    evidence: dict[str, SnapshotEvidence] = Field(default_factory=dict)
    # What the tightest hard budget had left when captured; None when there is none.
    budget_remaining_usd: Decimal | None = None

    def candidates(self) -> dict[str, Candidate]:
        return {entry.alias: entry.candidate() for entry in self.deployments}

    def deployment(self, alias: str) -> SnapshotDeployment | None:
        for entry in self.deployments:
            if entry.alias == alias:
                return entry
        return None

    def inputs(
        self,
        request: RoutingRequest,
        policy: PolicyDocument,
        *,
        candidates: Mapping[str, Candidate] | None = None,
        apply_budget: bool = True,
    ) -> RoutingInputs:
        """The engine's inputs for one request under one policy, from this snapshot alone.

        ``candidates`` lets a caller that decides many requests build them once.
        """
        evidence = self.evidence.get(request.task_class)
        if evidence is None:
            raise SnapshotError(
                f"the snapshot holds no evidence for task class {request.task_class!r}"
            )
        aliases_of: dict[str, list[str]] = {}
        for entry in self.deployments:
            if entry.deployment_id is not None:
                aliases_of.setdefault(entry.deployment_id, []).append(entry.alias)

        results = tuple(
            QualityResult(
                evaluation_set=result.evaluation_set,
                evaluation_set_version=result.evaluation_set_version,
                deployment_alias=alias,
                capability_version=result.capability_version,
                sample_count=result.sample_count,
                pass_rate=result.pass_rate,
                evaluated_at=result.evaluated_at,
            )
            for result in evidence.quality_results
            for alias in aliases_of.get(result.deployment_id, ())
        )
        stats = OutputTokenStats(
            by_deployment={
                alias: TokenStat(stat.sample_count, stat.average)
                for deployment_id, stat in evidence.output_by_deployment.items()
                for alias in aliases_of.get(deployment_id, ())
            },
            task_class=None
            if evidence.output_task_class is None
            else TokenStat(
                evidence.output_task_class.sample_count, evidence.output_task_class.average
            ),
        )
        sets = {
            item.name: EvaluationSetInfo(
                item.name, item.version, item.task_class, item.scoring_method
            )
            for item in evidence.evaluation_sets
        }
        return RoutingInputs(
            request=request,
            policy=policy,
            candidates=candidates if candidates is not None else self.candidates(),
            evaluation_sets=sets,
            quality_results=results,
            output_stats=stats,
            budget_remaining_usd=self.budget_remaining_usd if apply_budget else None,
        )

    def canonical_json(self) -> str:
        return canonical(self.model_dump(mode="json"))

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def canonical(payload: Any) -> str:
    """Sorted keys, no spaces: one text per value, so equal documents hash equal."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_for(
    candidate: Candidate,
    *,
    deployment_id: str | None = None,
    deployment_name: str | None = None,
    model_id: str | None = None,
    provider_type: str | None = None,
    host: str | None = None,
    rate_card_id: str | None = None,
) -> SnapshotDeployment:
    """The document entry for an engine candidate (what the gateway captures)."""
    rate = candidate.rate_card
    latency = candidate.latency
    capabilities = candidate.capabilities
    return SnapshotDeployment(
        alias=candidate.alias,
        provider=candidate.provider,
        capabilities=SnapshotCapabilities(
            chat=capabilities.chat,
            streaming=capabilities.streaming,
            system_messages=capabilities.system_messages,
            developer_role=capabilities.developer_role,
            max_output_tokens=capabilities.max_output_tokens,
            context_window=capabilities.context_window,
        ),
        capability_version=candidate.capability_version,
        enabled=candidate.enabled,
        circuit_open=candidate.circuit_open,
        region=candidate.region,
        region_verified=candidate.region_verified,
        rate_card=None
        if rate is None
        else SnapshotRateCard(
            currency=rate.currency,
            input_per_million=rate.input_per_million,
            output_per_million=rate.output_per_million,
            source=rate.source,
            verified=rate.verified,
            effective_from=rate.effective_from,
            rate_card_id=rate_card_id,
        ),
        latency=None
        if latency is None
        else SnapshotLatency(
            ttfb_ms=latency.ttfb_ms,
            ms_per_output_token=latency.ms_per_output_token,
            source=latency.source,
            verified=latency.verified,
        ),
        reliability=candidate.reliability,
        deployment_id=deployment_id,
        deployment_name=deployment_name,
        model_id=model_id,
        provider_type=provider_type,
        host=host,
    )


def task_classes_of(requests: Iterable[RoutingRequest]) -> list[str]:
    """The task classes a set of requests needs evidence for, sorted."""
    return sorted({request.task_class for request in requests})
