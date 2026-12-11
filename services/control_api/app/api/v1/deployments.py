"""Deployments: callable upstream models and what is known of them (SPEC.md 6.1, 10.4, 11.1).

A deployment is a provider account plus a model identity, with a capability
profile, a rate card and declared performance priors. Everything the router may
rely on is *declared* here by an administrator and labelled with a source and a
``verified`` flag, so an explanation can say where a price came from. Unknown
capabilities are unsupported, never inferred from a model name.

Changing what a deployment *is* (its model, its capabilities, its limits) makes a
new capability profile version. Quality results are valid for one version, so
that is what makes an old result stale rather than silently applying to a
different model.
"""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.connect import capability_dict, current_profile, current_rate_card, last_health, money
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, Now, authorize_org, member_org_ids, role_in
from app.identity.rbac import Permission, can
from app.models import (
    AliasDeployment,
    CapabilityProfile,
    Deployment,
    DeploymentHealth,
    OutputTokenStat,
    ProviderAccount,
    QualityGateResult,
    RateCard,
)

router = APIRouter(prefix="/api/v1", tags=["connect"])

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_REGION = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_SOURCE = Literal["provider_list_price", "admin_declared"]
_PRIOR_SOURCE = Literal["admin_declared", "integration_test"]


class CapabilitiesBody(StrictModel):
    """What the deployment is declared to support. Anything omitted is unsupported."""

    chat: bool = False
    streaming: bool = False
    stream_usage: bool = False
    system_messages: bool = False
    developer_role: bool = False


class RateCardBody(StrictModel):
    # The MVP accounts in one currency (SPEC.md section 14.3).
    currency: Literal["USD"] = "USD"
    input_per_million: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    output_per_million: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    source: _SOURCE = "admin_declared"
    verified: bool = False


class LatencyPriorBody(StrictModel):
    """predicted duration = ttfb_ms + ms_per_output_token x output tokens."""

    ttfb_ms: int = Field(ge=1, le=600_000)
    ms_per_output_token: Decimal = Field(ge=0, max_digits=12, decimal_places=4)
    source: _PRIOR_SOURCE = "admin_declared"
    verified: bool = False


class TimeoutsBody(StrictModel):
    """Per-deployment overrides; omitted ones use the gateway's defaults."""

    connect_seconds: float | None = Field(default=None, gt=0, le=600)
    first_byte_seconds: float | None = Field(default=None, gt=0, le=600)
    stream_idle_seconds: float | None = Field(default=None, gt=0, le=600)
    request_deadline_seconds: float | None = Field(default=None, gt=0, le=3600)


class DeploymentCreate(StrictModel):
    organization_id: UUID
    provider_account_id: UUID
    name: str = Field(min_length=1, max_length=63)
    model_id: str = Field(min_length=1, max_length=200)
    region: str | None = Field(default=None, max_length=32)
    region_verified: bool = False
    enabled: bool = True
    capabilities: CapabilitiesBody
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    rate_card: RateCardBody | None = None
    latency_prior: LatencyPriorBody | None = None
    reliability_prior: float | None = Field(default=None, ge=0, le=1)
    timeouts: TimeoutsBody | None = None
    # Calls in flight at once, across every gateway. Omitted: the gateway's default
    # ceiling (an unknown limit is not treated as unlimited).
    max_concurrency: int | None = Field(default=None, ge=1, le=100_000)
    # The provider's request rate limit for this deployment, if known (per minute).
    rate_limit_rpm: int | None = Field(default=None, ge=1, le=10_000_000)


class DeploymentUpdate(StrictModel):
    """Every field optional; ``null`` clears the optional ones."""

    enabled: bool | None = None
    model_id: str | None = Field(default=None, min_length=1, max_length=200)
    region: str | None = Field(default=None, max_length=32)
    region_verified: bool | None = None
    capabilities: CapabilitiesBody | None = None
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    rate_card: RateCardBody | None = None
    latency_prior: LatencyPriorBody | None = None
    reliability_prior: float | None = Field(default=None, ge=0, le=1)
    timeouts: TimeoutsBody | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=100_000)
    rate_limit_rpm: int | None = Field(default=None, ge=1, le=10_000_000)


class RateCardOut(BaseModel):
    currency: str
    input_per_million: str
    output_per_million: str
    source: str
    verified: bool
    valid_from: date


class HealthOut(BaseModel):
    status: Literal["ok", "failed"]
    checked_at: datetime
    latency_ms: int | None
    error_code: str | None


class DeploymentOut(BaseModel):
    id: UUID
    organization_id: UUID
    provider_account_id: UUID
    provider_name: str
    vendor: str
    name: str
    model_id: str
    region: str | None
    region_verified: bool
    enabled: bool
    capability_version: int
    capabilities: dict[str, bool]
    context_window: int | None
    max_output_tokens: int | None
    rate_card: RateCardOut | None
    latency_prior: dict[str, Any] | None
    reliability_prior: float | None
    timeouts: TimeoutsBody
    max_concurrency: int | None
    rate_limit_rpm: int | None
    last_health: HealthOut | None
    created_at: datetime
    updated_at: datetime


class DeploymentList(BaseModel):
    data: list[DeploymentOut]
    limit: int
    offset: int
    total: int


class HealthHistory(BaseModel):
    deployment_id: UUID
    samples: list[HealthOut]


def _check_name(name: str) -> None:
    if _NAME.fullmatch(name) is None:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            "Invalid request. name: lowercase letters, digits, . _ and -, up to 63 characters",
        )


def _check_region(region: str | None) -> None:
    if region is not None and _REGION.fullmatch(region) is None:
        raise ApiError(ErrorCode.INVALID_REQUEST, "Invalid request. region: not a valid label")


def deployment_out(
    db: Db, deployment: Deployment, provider: ProviderAccount, *, today: date
) -> DeploymentOut:
    profile = current_profile(db, deployment)
    rate = current_rate_card(db, deployment.id, today=today)
    health = last_health(db, deployment.id)
    return DeploymentOut(
        id=deployment.id,
        organization_id=deployment.org_id,
        provider_account_id=deployment.provider_account_id,
        provider_name=provider.name,
        vendor=provider.vendor,
        name=deployment.name,
        model_id=deployment.model_id,
        region=deployment.region,
        region_verified=deployment.region_verified,
        enabled=deployment.enabled,
        capability_version=deployment.capability_version,
        capabilities=capability_dict(profile),
        context_window=None if profile is None else profile.context_window,
        max_output_tokens=None if profile is None else profile.max_output_tokens,
        rate_card=None
        if rate is None
        else RateCardOut(
            currency=rate.currency,
            input_per_million=money(rate.input_per_million),
            output_per_million=money(rate.output_per_million),
            source=rate.source,
            verified=rate.verified,
            valid_from=rate.valid_from,
        ),
        latency_prior=deployment.latency_prior,
        reliability_prior=deployment.reliability_prior,
        timeouts=TimeoutsBody(
            connect_seconds=deployment.connect_timeout_seconds,
            first_byte_seconds=deployment.first_byte_timeout_seconds,
            stream_idle_seconds=deployment.stream_idle_timeout_seconds,
            request_deadline_seconds=deployment.request_deadline_seconds,
        ),
        max_concurrency=deployment.max_concurrency,
        rate_limit_rpm=deployment.rate_limit_rpm,
        last_health=None
        if health is None
        else HealthOut(
            status=health.status,
            checked_at=health.checked_at,
            latency_ms=health.latency_ms,
            error_code=health.error_code,
        ),
        created_at=deployment.created_at,
        updated_at=deployment.updated_at,
    )


def get_deployment_for(
    db: Db, auth: Auth, deployment_id: UUID, permission: Permission
) -> tuple[Deployment, ProviderAccount]:
    deployment = db.get(Deployment, deployment_id)
    if deployment is None:
        raise not_found("deployment")
    try:
        authorize_org(db, auth, deployment.org_id, permission)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            raise not_found("deployment") from exc
        raise
    provider = db.get(ProviderAccount, deployment.provider_account_id)
    if provider is None:  # the composite foreign key makes this impossible
        raise not_found("deployment")
    return deployment, provider


def _latency_prior_json(prior: LatencyPriorBody | None) -> dict[str, Any] | None:
    if prior is None:
        return None
    return {
        "ttfb_ms": prior.ttfb_ms,
        "ms_per_output_token": str(prior.ms_per_output_token),
        "source": prior.source,
        "verified": prior.verified,
    }


def _add_rate_card(db: Db, deployment: Deployment, body: RateCardBody, *, today: date) -> None:
    db.add(
        RateCard(
            org_id=deployment.org_id,
            deployment_id=deployment.id,
            currency=body.currency,
            input_per_million=body.input_per_million,
            output_per_million=body.output_per_million,
            source=body.source,
            verified=body.verified,
            valid_from=today,
        )
    )


@router.get(
    "/deployments",
    response_model=DeploymentList,
    summary="Deployments of your organizations",
    responses=COMMON_ERRORS,
)
def list_deployments(
    auth: Auth,
    db: Db,
    now: Now,
    organization_id: Annotated[UUID | None, Query()] = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> DeploymentList:
    org_ids = [
        org_id
        for org_id in member_org_ids(db, auth.user.id)
        if (organization_id is None or org_id == organization_id)
        and (role := role_in(db, auth.user.id, org_id)) is not None
        and can(role, Permission.DEPLOYMENTS_READ)
    ]
    where = Deployment.org_id.in_(org_ids)
    total = db.scalar(select(func.count()).select_from(Deployment).where(where)) or 0
    rows = db.execute(
        select(Deployment, ProviderAccount)
        .join(ProviderAccount, ProviderAccount.id == Deployment.provider_account_id)
        .where(where)
        .order_by(Deployment.name, Deployment.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return DeploymentList(
        data=[deployment_out(db, d, p, today=now.date()) for d, p in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.post(
    "/deployments",
    status_code=201,
    response_model=DeploymentOut,
    summary="Register a deployment",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "A deployment with that name exists"},
    },
)
def create_deployment(body: DeploymentCreate, auth: Auth, db: Db, now: Now) -> DeploymentOut:
    authorize_org(db, auth, body.organization_id, Permission.DEPLOYMENTS_MANAGE)
    _check_name(body.name)
    _check_region(body.region)
    provider = db.get(ProviderAccount, body.provider_account_id)
    # An account of another organization is "not found", never a validation hint.
    if provider is None or provider.org_id != body.organization_id:
        raise not_found("provider")

    timeouts = body.timeouts or TimeoutsBody()
    deployment = Deployment(
        org_id=body.organization_id,
        provider_account_id=provider.id,
        name=body.name,
        model_id=body.model_id,
        region=body.region,
        region_verified=body.region_verified and body.region is not None,
        enabled=body.enabled,
        capability_version=1,
        connect_timeout_seconds=timeouts.connect_seconds,
        first_byte_timeout_seconds=timeouts.first_byte_seconds,
        stream_idle_timeout_seconds=timeouts.stream_idle_seconds,
        request_deadline_seconds=timeouts.request_deadline_seconds,
        latency_prior=_latency_prior_json(body.latency_prior),
        reliability_prior=body.reliability_prior,
        max_concurrency=body.max_concurrency,
        rate_limit_rpm=body.rate_limit_rpm,
    )
    db.add(deployment)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "A deployment with that name exists.") from exc
    db.add(
        CapabilityProfile(
            deployment_id=deployment.id,
            version=1,
            org_id=deployment.org_id,
            capabilities=body.capabilities.model_dump(),
            context_window=body.context_window,
            max_output_tokens=body.max_output_tokens,
            source="admin_declared",
        )
    )
    if body.rate_card is not None:
        _add_rate_card(db, deployment, body.rate_card, today=now.date())
    audit.record(
        db,
        org_id=deployment.org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="deployment.created",
        subject=f"deployment:{deployment.id}",
        metadata={"name": deployment.name, "provider_account_id": str(provider.id)},
    )
    db.commit()
    return deployment_out(db, deployment, provider, today=now.date())


@router.get(
    "/deployments/{deployment_id}",
    response_model=DeploymentOut,
    summary="One deployment",
    responses=COMMON_ERRORS,
)
def get_deployment(deployment_id: UUID, auth: Auth, db: Db, now: Now) -> DeploymentOut:
    deployment, provider = get_deployment_for(db, auth, deployment_id, Permission.DEPLOYMENTS_READ)
    return deployment_out(db, deployment, provider, today=now.date())


@router.patch(
    "/deployments/{deployment_id}",
    response_model=DeploymentOut,
    summary="Change a deployment",
    description="Changing the model, capabilities or limits creates a new capability "
    "profile version, which makes earlier quality results stale. A new rate card applies "
    "from today; the history is kept.",
    responses=COMMON_ERRORS,
)
def update_deployment(
    deployment_id: UUID, body: DeploymentUpdate, auth: Auth, db: Db, now: Now
) -> DeploymentOut:
    deployment, provider = get_deployment_for(
        db, auth, deployment_id, Permission.DEPLOYMENTS_MANAGE
    )
    given = body.model_fields_set
    changed: list[str] = []

    if "region" in given:
        _check_region(body.region)
        deployment.region = body.region
        changed.append("region")
    if "region_verified" in given and body.region_verified is not None:
        deployment.region_verified = body.region_verified and deployment.region is not None
        changed.append("region_verified")
    if "enabled" in given and body.enabled is not None:
        deployment.enabled = body.enabled
        changed.append("enabled")
    if "reliability_prior" in given:
        deployment.reliability_prior = body.reliability_prior
        changed.append("reliability_prior")
    if "latency_prior" in given:
        deployment.latency_prior = _latency_prior_json(body.latency_prior)
        changed.append("latency_prior")
    if "timeouts" in given:
        timeouts = body.timeouts or TimeoutsBody()
        deployment.connect_timeout_seconds = timeouts.connect_seconds
        deployment.first_byte_timeout_seconds = timeouts.first_byte_seconds
        deployment.stream_idle_timeout_seconds = timeouts.stream_idle_seconds
        deployment.request_deadline_seconds = timeouts.request_deadline_seconds
        changed.append("timeouts")
    if "rate_card" in given and body.rate_card is not None:
        _add_rate_card(db, deployment, body.rate_card, today=now.date())
        changed.append("rate_card")
    # Capacity is operational, not what the model is: no new profile version.
    if "max_concurrency" in given:
        deployment.max_concurrency = body.max_concurrency
        changed.append("max_concurrency")
    if "rate_limit_rpm" in given:
        deployment.rate_limit_rpm = body.rate_limit_rpm
        changed.append("rate_limit_rpm")

    # What the deployment *is*: a new profile version, so earlier results go stale.
    profile = current_profile(db, deployment)
    identity_changed = False
    model_id = deployment.model_id
    if "model_id" in given and body.model_id is not None and body.model_id != model_id:
        model_id = body.model_id
        identity_changed = True
    capabilities = capability_dict(profile)
    if "capabilities" in given and body.capabilities is not None:
        new_capabilities = body.capabilities.model_dump()
        identity_changed = identity_changed or new_capabilities != capabilities
        capabilities = new_capabilities
    context_window = None if profile is None else profile.context_window
    max_output = None if profile is None else profile.max_output_tokens
    if "context_window" in given and body.context_window != context_window:
        context_window, identity_changed = body.context_window, True
    if "max_output_tokens" in given and body.max_output_tokens != max_output:
        max_output, identity_changed = body.max_output_tokens, True
    if identity_changed:
        deployment.model_id = model_id
        deployment.capability_version += 1
        db.add(
            CapabilityProfile(
                deployment_id=deployment.id,
                version=deployment.capability_version,
                org_id=deployment.org_id,
                capabilities=capabilities,
                context_window=context_window,
                max_output_tokens=max_output,
                source="admin_declared",
            )
        )
        changed.append("capability_profile")

    if changed:
        deployment.updated_at = datetime.now(UTC)
        audit.record(
            db,
            org_id=deployment.org_id,
            actor=audit.actor_for_user(auth.user.id),
            event="deployment.updated",
            subject=f"deployment:{deployment.id}",
            metadata={"changed": changed, "capability_version": deployment.capability_version},
        )
        db.commit()
    return deployment_out(db, deployment, provider, today=now.date())


@router.delete(
    "/deployments/{deployment_id}",
    status_code=204,
    summary="Delete a deployment",
    description="Only a deployment that no alias uses can be deleted. Its prices, capability "
    "history, health samples and quality results go with it; past routing decisions keep "
    "the id they were made with. To stop routing to a deployment without deleting it, "
    "disable it.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "An alias still uses the deployment"},
    },
)
def delete_deployment(deployment_id: UUID, auth: Auth, db: Db) -> None:
    deployment, _ = get_deployment_for(db, auth, deployment_id, Permission.DEPLOYMENTS_MANAGE)
    in_use = db.scalar(
        select(func.count())
        .select_from(AliasDeployment)
        .where(AliasDeployment.deployment_id == deployment.id)
    )
    if in_use:
        raise ApiError(
            ErrorCode.CONFLICT,
            "An alias still uses this deployment; remove it from the alias first.",
        )
    # Everything that belongs to the deployment goes first (the foreign keys require it).
    db.execute(delete(QualityGateResult).where(QualityGateResult.deployment_id == deployment.id))
    db.execute(delete(DeploymentHealth).where(DeploymentHealth.deployment_id == deployment.id))
    db.execute(delete(RateCard).where(RateCard.deployment_id == deployment.id))
    db.execute(delete(CapabilityProfile).where(CapabilityProfile.deployment_id == deployment.id))
    # Derived data with no foreign key: rebuildable, and useless without its deployment.
    db.execute(delete(OutputTokenStat).where(OutputTokenStat.deployment_id == deployment.id))
    audit.record(
        db,
        org_id=deployment.org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="deployment.deleted",
        subject=f"deployment:{deployment.id}",
        metadata={
            "name": deployment.name,
            "provider_account_id": str(deployment.provider_account_id),
        },
    )
    db.delete(deployment)
    db.commit()


@router.get(
    "/deployments/{deployment_id}/health",
    response_model=HealthHistory,
    summary="Recent health probes of a deployment",
    description="Probe samples, newest first. This is what was last observed, not a "
    "live status; probe the provider with `POST /providers/{id}/test`.",
    responses=COMMON_ERRORS,
)
def deployment_health(deployment_id: UUID, auth: Auth, db: Db, limit: Limit = 20) -> HealthHistory:
    deployment, _ = get_deployment_for(db, auth, deployment_id, Permission.DEPLOYMENTS_READ)
    rows = db.scalars(
        select(DeploymentHealth)
        .where(DeploymentHealth.deployment_id == deployment.id)
        .order_by(DeploymentHealth.checked_at.desc())
        .limit(limit)
    ).all()
    return HealthHistory(
        deployment_id=deployment.id,
        samples=[
            HealthOut(
                status=r.status,
                checked_at=r.checked_at,
                latency_ms=r.latency_ms,
                error_code=r.error_code,
            )
            for r in rows
        ],
    )
