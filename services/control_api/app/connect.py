"""Tenax Connect: provider accounts, deployments and the project catalog (SPEC.md 6.1, 10.4).

Shared logic for the Connect routes and for anything else that needs to know what
a project can route to (policy validation, the development seed).

Credentials are handled in exactly one direction here: a plaintext secret arrives
in a request, is sealed to the gateway's public key, and is never held again.
Nothing in this module can read one back.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session
from tenax_security.vault import CredentialSealer

from app.models import (
    AliasDeployment,
    CapabilityProfile,
    Deployment,
    DeploymentHealth,
    ModelAlias,
    ProviderAccount,
    RateCard,
)

# A secret shorter than this is not worth showing any of; "last four" would be a quarter of it.
_MIN_SECRET_FOR_HINT = 12


# --- credentials --------------------------------------------------------------------------


def credential_context(org_id: UUID, provider_account_id: UUID) -> str:
    """What a sealed credential is bound to: it opens only for this organization and account."""
    return f"{org_id}:{provider_account_id}"


@dataclass(frozen=True, slots=True)
class SealedFields:
    sealed: bytes
    key_id: str
    last4: str | None


def seal_credential(
    sealer: CredentialSealer, *, org_id: UUID, provider_account_id: UUID, secret: str
) -> SealedFields:
    blob = sealer.seal(secret, context=credential_context(org_id, provider_account_id))
    last4 = secret[-4:] if len(secret) >= _MIN_SECRET_FOR_HINT else None
    return SealedFields(sealed=blob, key_id=sealer.active_key_id, last4=last4)


def apply_credential(account: ProviderAccount, fields: SealedFields, *, now: datetime) -> None:
    account.secret_sealed = fields.sealed
    account.secret_key_id = fields.key_id
    account.secret_last4 = fields.last4
    account.credential_rotated_at = now


# --- verification ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProbeResult:
    ok: bool
    latency_ms: int | None = None
    # A safe, fixed vocabulary (UPSTREAM_UNREACHABLE, UPSTREAM_REJECTED_CREDENTIAL...):
    # never a provider response body.
    error_code: str | None = None


class ProbeUnavailable(Exception):
    """Nothing could be asked to probe (no gateway configured, or it did not answer)."""


class UpstreamProber(Protocol):
    """Probes an upstream with its real credential, which only the gateway can open."""

    def probe(self, *, org_id: UUID, provider_account_id: UUID) -> ProbeResult: ...


class UnconfiguredProber:
    def probe(self, *, org_id: UUID, provider_account_id: UUID) -> ProbeResult:
        raise ProbeUnavailable("no gateway is configured to verify providers")


def record_verification(
    db: Session, account: ProviderAccount, result: ProbeResult, *, now: datetime
) -> None:
    """Fold a probe result into the account. A disabled account stays disabled."""
    account.last_verified_at = now if result.ok else account.last_verified_at
    account.last_error = None if result.ok else (result.error_code or "UPSTREAM_ERROR")
    if account.status != "disabled":
        account.status = "active" if result.ok else "failed"
    # One health sample per deployment on the account, so the catalog shows it.
    deployments = db.scalars(
        select(Deployment).where(
            Deployment.org_id == account.org_id, Deployment.provider_account_id == account.id
        )
    ).all()
    for deployment in deployments:
        db.add(
            DeploymentHealth(
                org_id=account.org_id,
                deployment_id=deployment.id,
                checked_at=now,
                status="ok" if result.ok else "failed",
                latency_ms=result.latency_ms,
                error_code=None if result.ok else (result.error_code or "UPSTREAM_ERROR"),
            )
        )


# --- the catalog as a project sees it ----------------------------------------------------------


def current_rate_card(
    db: Session, deployment_id: UUID, *, today: date | None = None
) -> RateCard | None:
    today = today or datetime.now(UTC).date()
    return db.scalar(
        select(RateCard)
        .where(RateCard.deployment_id == deployment_id, RateCard.valid_from <= today)
        .order_by(RateCard.valid_from.desc(), RateCard.created_at.desc())
        .limit(1)
    )


def current_profile(db: Session, deployment: Deployment) -> CapabilityProfile | None:
    return db.get(CapabilityProfile, (deployment.id, deployment.capability_version))


def last_health(db: Session, deployment_id: UUID) -> DeploymentHealth | None:
    return db.scalar(
        select(DeploymentHealth)
        .where(DeploymentHealth.deployment_id == deployment_id)
        .order_by(DeploymentHealth.checked_at.desc())
        .limit(1)
    )


@dataclass(frozen=True, slots=True)
class CatalogFacts:
    """What policy validation needs to know about a project's aliases (SPEC.md 9.3)."""

    aliases: frozenset[str]
    provider_by_alias: dict[str, str]
    region_by_alias: dict[str, str | None]


def primary_deployments(
    db: Session, project_id: UUID
) -> dict[str, tuple[Deployment, ProviderAccount]]:
    """Each active alias of a project as its primary deployment.

    The primary is the approved link with the lowest priority number (ties by
    deployment name). Whether it is enabled or its account active is not a
    question about existence: the router reports that as an ineligibility reason.
    """
    rows = db.execute(
        select(ModelAlias.alias, Deployment, ProviderAccount)
        .join(AliasDeployment, AliasDeployment.alias_id == ModelAlias.id)
        .join(Deployment, Deployment.id == AliasDeployment.deployment_id)
        .join(ProviderAccount, ProviderAccount.id == Deployment.provider_account_id)
        .where(
            ModelAlias.project_id == project_id,
            ModelAlias.status == "active",
            AliasDeployment.approval_status == "approved",
        )
        .order_by(ModelAlias.alias, AliasDeployment.priority, Deployment.name)
    ).all()
    primaries: dict[str, tuple[Deployment, ProviderAccount]] = {}
    for alias, deployment, account in rows:
        primaries.setdefault(alias, (deployment, account))  # rows are ordered
    return primaries


def project_catalog_facts(db: Session, project_id: UUID) -> CatalogFacts:
    primaries = primary_deployments(db, project_id)
    aliases = set(primaries)
    # An active alias with no approved deployment still exists as a name.
    aliases.update(
        db.scalars(
            select(ModelAlias.alias).where(
                ModelAlias.project_id == project_id, ModelAlias.status == "active"
            )
        )
    )
    return CatalogFacts(
        aliases=frozenset(aliases),
        provider_by_alias={alias: account.vendor for alias, (_, account) in primaries.items()},
        region_by_alias={alias: dep.region for alias, (dep, _) in primaries.items()},
    )


def capability_dict(profile: CapabilityProfile | None) -> dict[str, Any]:
    base = {
        "chat": False,
        "streaming": False,
        "stream_usage": False,
        "system_messages": False,
        "developer_role": False,
    }
    if profile is not None:
        base.update({k: bool(v) for k, v in profile.capabilities.items() if k in base})
    return base


def money(value: Decimal) -> str:
    return format(value.normalize(), "f") if value != 0 else "0"
