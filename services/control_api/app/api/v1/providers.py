"""Provider accounts and their credentials (SPEC.md sections 10.4, 11.1, 13.2).

An organization's account with an upstream: where to call it and how to
authenticate. The credential goes in through ``secret`` on create and rotate, is
sealed to the gateway's public key on the way in, and is never returned: the most
that is ever shown is whether one exists and its last four characters.

Verification needs the real credential, which this service cannot open, so it
asks the gateway to probe the upstream and records the answer.

The endpoint cannot be changed after creation. A stored credential is bound to the
host it was entered for; pointing the same secret at a different host would be a
quiet way to send it somewhere new, so that is a new account with a new secret.
"""

import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from tenax_security.egress import EgressError, parse_allowed_hosts, validate_upstream_url

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.connect import (
    ProbeUnavailable,
    apply_credential,
    record_verification,
    seal_credential,
)
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import (
    Auth,
    Db,
    Now,
    Prober,
    Sealer,
    SettingsDep,
    authorize_org,
    member_org_ids,
    role_in,
)
from app.identity.rbac import Permission, can
from app.models import Deployment, ProviderAccount
from app.settings import Settings

router = APIRouter(prefix="/api/v1", tags=["connect"])

_VENDOR = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")


Vendor = Annotated[str, Field(min_length=1, max_length=32)]


class ProviderOut(BaseModel):
    id: UUID
    organization_id: UUID
    name: str
    provider_type: str
    vendor: str
    base_url: str
    status: Literal["pending", "active", "failed", "disabled"]
    has_credential: bool
    # "...abcd" when a credential exists and is long enough to hint at; never more.
    credential_hint: str | None
    credential_key_id: str | None
    credential_rotated_at: datetime | None
    last_verified_at: datetime | None
    last_error: str | None
    created_at: datetime


class ProviderList(BaseModel):
    data: list[ProviderOut]
    limit: int
    offset: int
    total: int


class ProviderCreate(StrictModel):
    organization_id: UUID
    name: str = Field(min_length=1, max_length=100)
    # How the gateway talks to it: an OpenAI-style Chat Completions server, or
    # Anthropic's native Messages API.
    provider_type: Literal["openai_compatible", "anthropic"] = "openai_compatible"
    vendor: Vendor
    base_url: str = Field(min_length=1, max_length=500)
    # Optional: a local model server may need none. SecretStr keeps it out of any
    # repr, log line or error that touches the model.
    secret: SecretStr | None = Field(default=None, min_length=1, max_length=1024)


class CredentialRotate(StrictModel):
    secret: SecretStr = Field(min_length=1, max_length=1024)


class ProviderUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    # Only switching off, or asking to be verified again, is a status an
    # administrator may set. "active" is earned by a successful verification.
    status: Literal["disabled", "pending"] | None = None


class VerificationOut(BaseModel):
    status: Literal["pending", "active", "failed", "disabled"]
    ok: bool
    latency_ms: int | None
    error_code: str | None
    checked_at: datetime


def provider_out(account: ProviderAccount) -> ProviderOut:
    return ProviderOut(
        id=account.id,
        organization_id=account.org_id,
        name=account.name,
        provider_type=account.provider_type,
        vendor=account.vendor,
        base_url=account.base_url,
        status=account.status,
        has_credential=account.secret_sealed is not None,
        credential_hint=f"...{account.secret_last4}" if account.secret_last4 else None,
        credential_key_id=account.secret_key_id,
        credential_rotated_at=account.credential_rotated_at,
        last_verified_at=account.last_verified_at,
        last_error=account.last_error,
        created_at=account.created_at,
    )


def check_endpoint(settings: Settings, base_url: str) -> None:
    try:
        validate_upstream_url(
            base_url,
            allowed_hosts=parse_allowed_hosts(settings.upstream_allowed_hosts),
            require_https=settings.upstream_require_https,
        )
    except EgressError as exc:
        raise ApiError(ErrorCode.INVALID_REQUEST, f"Invalid request. base_url: {exc}") from exc


def get_account(db: Db, auth: Auth, provider_id: UUID, permission: Permission) -> ProviderAccount:
    """The account, if the caller's organization owns it and their role may do this."""
    account = db.get(ProviderAccount, provider_id)
    if account is None:
        raise not_found("provider")
    try:
        authorize_org(db, auth, account.org_id, permission)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            raise not_found("provider") from exc
        raise
    return account


@router.get(
    "/providers",
    response_model=ProviderList,
    summary="Provider accounts of your organizations",
    responses=COMMON_ERRORS,
)
def list_providers(
    auth: Auth,
    db: Db,
    organization_id: Annotated[UUID | None, Query()] = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> ProviderList:
    org_ids = [
        org_id
        for org_id in member_org_ids(db, auth.user.id)
        if (organization_id is None or org_id == organization_id)
        and (role := role_in(db, auth.user.id, org_id)) is not None
        and can(role, Permission.PROVIDERS_READ)
    ]
    where = ProviderAccount.org_id.in_(org_ids)
    total = db.scalar(select(func.count()).select_from(ProviderAccount).where(where)) or 0
    rows = db.scalars(
        select(ProviderAccount)
        .where(where)
        .order_by(ProviderAccount.name, ProviderAccount.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return ProviderList(
        data=[provider_out(a) for a in rows], limit=limit, offset=offset, total=total
    )


@router.post(
    "/providers",
    status_code=201,
    response_model=ProviderOut,
    summary="Register a provider account",
    description="`secret` is sealed to the gateway's public key and cannot be read back. "
    "The account starts `pending`; verify it with `POST /providers/{id}/test`.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "An account with that name exists"},
    },
)
def create_provider(
    body: ProviderCreate, auth: Auth, db: Db, settings: SettingsDep, sealer: Sealer, now: Now
) -> ProviderOut:
    authorize_org(db, auth, body.organization_id, Permission.PROVIDERS_MANAGE)
    if _VENDOR.fullmatch(body.vendor) is None:
        raise ApiError(ErrorCode.INVALID_REQUEST, "Invalid request. vendor: not a valid label")
    check_endpoint(settings, body.base_url)

    account_id = uuid4()  # chosen first: the sealed credential is bound to it
    account = ProviderAccount(
        id=account_id,
        org_id=body.organization_id,
        name=body.name,
        provider_type=body.provider_type,
        vendor=body.vendor,
        base_url=body.base_url.rstrip("/"),
        status="pending",
        created_by=auth.user.id,
    )
    if body.secret is not None:
        apply_credential(
            account,
            seal_credential(
                sealer,
                org_id=account.org_id,
                provider_account_id=account_id,
                secret=body.secret.get_secret_value(),
            ),
            now=now,
        )
    db.add(account)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "A provider account with that name exists.") from exc
    audit.record(
        db,
        org_id=account.org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="provider.created",
        subject=f"provider:{account.id}",
        metadata={"vendor": account.vendor, "has_credential": account.secret_sealed is not None},
    )
    db.commit()
    return provider_out(account)


@router.get(
    "/providers/{provider_id}",
    response_model=ProviderOut,
    summary="One provider account",
    responses=COMMON_ERRORS,
)
def get_provider(provider_id: UUID, auth: Auth, db: Db) -> ProviderOut:
    return provider_out(get_account(db, auth, provider_id, Permission.PROVIDERS_READ))


@router.patch(
    "/providers/{provider_id}",
    response_model=ProviderOut,
    summary="Rename, disable or re-enable a provider account",
    responses=COMMON_ERRORS,
)
def update_provider(provider_id: UUID, body: ProviderUpdate, auth: Auth, db: Db) -> ProviderOut:
    account = get_account(db, auth, provider_id, Permission.PROVIDERS_MANAGE)
    changes: dict[str, str] = {}
    if body.name is not None and body.name != account.name:
        changes["name"] = body.name
        account.name = body.name
    if body.status is not None and body.status != account.status:
        changes["status"] = body.status
        account.status = body.status
    if changes:
        audit.record(
            db,
            org_id=account.org_id,
            actor=audit.actor_for_user(auth.user.id),
            event="provider.updated",
            subject=f"provider:{account.id}",
            metadata=changes,
        )
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise ApiError(ErrorCode.CONFLICT, "A provider account with that name exists.") from exc
    return provider_out(account)


@router.post(
    "/providers/{provider_id}/rotate-credential",
    response_model=ProviderOut,
    summary="Replace the credential without downtime",
    description="The gateway uses the new credential within its catalog cache time (2 s by "
    "default) and is not restarted. Verify it afterwards with `/test`.",
    responses=COMMON_ERRORS,
)
def rotate_credential(
    provider_id: UUID, body: CredentialRotate, auth: Auth, db: Db, sealer: Sealer, now: Now
) -> ProviderOut:
    account = get_account(db, auth, provider_id, Permission.PROVIDERS_MANAGE)
    apply_credential(
        account,
        seal_credential(
            sealer,
            org_id=account.org_id,
            provider_account_id=account.id,
            secret=body.secret.get_secret_value(),
        ),
        now=now,
    )
    if account.status == "failed":
        account.status = "pending"  # the old failure was about the old credential
        account.last_error = None
    audit.record(
        db,
        org_id=account.org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="provider.credential_rotated",
        subject=f"provider:{account.id}",
        metadata={"key_id": account.secret_key_id},
    )
    db.commit()
    return provider_out(account)


@router.post(
    "/providers/{provider_id}/test",
    response_model=VerificationOut,
    summary="Verify the provider with its stored credential",
    description="The gateway opens the credential and makes a safe, minimal request "
    "(a model listing). A failure is reported as a code, never as the upstream's reply.",
    responses={
        **COMMON_ERRORS,
        503: {"model": ErrorResponse, "description": "The gateway could not be asked"},
    },
)
def test_provider(
    provider_id: UUID, auth: Auth, db: Db, prober: Prober, now: Now
) -> VerificationOut:
    account = get_account(db, auth, provider_id, Permission.PROVIDERS_MANAGE)
    if account.status == "disabled":
        raise ApiError(ErrorCode.CONFLICT, "A disabled provider account is not probed.")
    try:
        result = prober.probe(org_id=account.org_id, provider_account_id=account.id)
    except ProbeUnavailable as exc:
        raise ApiError(ErrorCode.UNAVAILABLE, "The gateway could not verify the provider.") from exc

    record_verification(db, account, result, now=now)
    audit.record(
        db,
        org_id=account.org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="provider.verified" if result.ok else "provider.verification_failed",
        subject=f"provider:{account.id}",
        metadata={"error_code": result.error_code},
    )
    db.commit()
    return VerificationOut(
        status=account.status,
        ok=result.ok,
        latency_ms=result.latency_ms,
        error_code=result.error_code,
        checked_at=now,
    )


@router.delete(
    "/providers/{provider_id}",
    status_code=204,
    summary="Delete a provider account and its credential",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "Deployments still use it"},
    },
)
def delete_provider(provider_id: UUID, auth: Auth, db: Db) -> None:
    account = get_account(db, auth, provider_id, Permission.PROVIDERS_MANAGE)
    in_use = db.scalar(
        select(func.count())
        .select_from(Deployment)
        .where(Deployment.org_id == account.org_id, Deployment.provider_account_id == account.id)
    )
    if in_use:
        raise ApiError(
            ErrorCode.CONFLICT,
            "Deployments still use this account; delete them first.",
        )
    audit.record(
        db,
        org_id=account.org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="provider.deleted",
        subject=f"provider:{account.id}",
        metadata={"vendor": account.vendor},
    )
    db.delete(account)  # the sealed credential goes with the row
    db.commit()
