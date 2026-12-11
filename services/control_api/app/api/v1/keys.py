"""Virtual API keys: what an application uses to call the gateway (SPEC.md 13.2, 22).

A key is bound to one project and carries only the ``inference`` scope; it
cannot sign in here or change anything. The key itself is generated here, shown
**once** in the response that creates it, and never stored: only its SHA-256
and a short, non-secret prefix are kept, so neither a database leak nor this API
can reveal a usable key afterwards. Losing one means rotating it.

Keys are looked up by the gateway on every request, so a revocation, an expiry
or a change of limits takes effect on the next call.

A key may carry limits (Phase 4): requests per minute, tokens per minute
(counted at an estimate when the request starts and corrected by its reported
usage) and requests in progress at once. The gateway enforces them across every
instance; a request over a limit gets ``429 RATE_LIMITED`` with ``Retry-After``.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from tenax_security.virtual_keys import KeyEnvironment, generate_key, hash_key, key_prefix

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, Now, authorize_project
from app.identity.rbac import Permission
from app.models import Project, VirtualApiKey

router = APIRouter(prefix="/api/v1", tags=["keys"])

# A project cannot accumulate keys without bound; revoke or let old ones expire.
MAX_ACTIVE_KEYS_PER_PROJECT = 200
# A key that never expires is allowed; one that does may not outlive this.
MAX_KEY_LIFETIME = timedelta(days=5 * 365)
MAX_ROTATION_GRACE_SECONDS = 7 * 24 * 3600

KeyStatus = Literal["active", "expired", "revoked"]


class KeyCreate(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[Literal["inference"]] = Field(default=["inference"], min_length=1, max_length=1)
    # Must carry a time zone and be in the future. Omit for a key that does not expire.
    expires_at: datetime | None = None


class KeyRotate(StrictModel):
    # How long the old key keeps working, so clients can switch over. 0 revokes it now.
    grace_seconds: int = Field(default=3600, ge=0, le=MAX_ROTATION_GRACE_SECONDS)


class KeyLimits(StrictModel):
    """``null`` means no limit of that kind."""

    rate_limit_rpm: int | None = Field(default=None, ge=1, le=1_000_000)
    rate_limit_tpm: int | None = Field(default=None, ge=1, le=1_000_000_000)
    max_concurrent_requests: int | None = Field(default=None, ge=1, le=100_000)


class KeyOut(BaseModel):
    id: UUID
    name: str
    # The first characters of the key, to recognise it in a list. Not enough to use it.
    key_prefix: str
    scopes: list[str]
    status: KeyStatus
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    # When the gateway last accepted this key (approximate: recorded at most once a minute).
    last_used_at: datetime | None
    limits: KeyLimits


class KeyCreated(KeyOut):
    # The key itself. Shown only in this response; it cannot be retrieved again.
    secret: str


class KeyList(BaseModel):
    data: list[KeyOut]
    limit: int
    offset: int
    total: int


def _aware(value: datetime) -> datetime:
    # SQLite (tests) returns naive timestamps; everything is stored in UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _status(key: VirtualApiKey, now: datetime) -> KeyStatus:
    if key.revoked_at is not None:
        return "revoked"
    if key.expires_at is not None and _aware(key.expires_at) <= now:
        return "expired"
    return "active"


def _out(key: VirtualApiKey, now: datetime) -> KeyOut:
    return KeyOut(
        id=key.id,
        name=key.name,
        key_prefix=key.key_prefix,
        scopes=list(key.scopes),
        status=_status(key, now),
        created_at=key.created_at,
        expires_at=key.expires_at,
        revoked_at=key.revoked_at,
        last_used_at=key.last_used_at,
        limits=_limits(key),
    )


def _limits(key: VirtualApiKey) -> KeyLimits:
    return KeyLimits(
        rate_limit_rpm=key.rate_limit_rpm,
        rate_limit_tpm=key.rate_limit_tpm,
        max_concurrent_requests=key.max_concurrent_requests,
    )


def _environment(project: Project) -> KeyEnvironment:
    return "live" if project.environment == "production" else "test"


def _check_expiry(expires_at: datetime | None, now: datetime) -> datetime | None:
    if expires_at is None:
        return None
    if expires_at.tzinfo is None:
        raise ApiError(
            ErrorCode.INVALID_REQUEST, "Invalid request. expires_at: must include a time zone"
        )
    moment = expires_at.astimezone(UTC)
    if moment <= now:
        raise ApiError(
            ErrorCode.INVALID_REQUEST, "Invalid request. expires_at: must be in the future"
        )
    if moment > now + MAX_KEY_LIFETIME:
        raise ApiError(
            ErrorCode.INVALID_REQUEST, "Invalid request. expires_at: more than five years away"
        )
    return moment


def _active_count(db: Db, project: Project, now: datetime) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(VirtualApiKey)
            .where(
                VirtualApiKey.project_id == project.id,
                VirtualApiKey.revoked_at.is_(None),
                (VirtualApiKey.expires_at.is_(None)) | (VirtualApiKey.expires_at > now),
            )
        )
        or 0
    )


def _find(db: Db, project: Project, key_id: UUID) -> VirtualApiKey:
    key = db.scalar(
        select(VirtualApiKey).where(
            VirtualApiKey.id == key_id, VirtualApiKey.project_id == project.id
        )
    )
    if key is None:
        raise not_found("key")
    return key


def _issue(
    db: Db,
    *,
    project: Project,
    name: str,
    scopes: list[str],
    expires_at: datetime | None,
    limits: KeyLimits | None = None,
) -> tuple[VirtualApiKey, str]:
    secret = generate_key(_environment(project))
    applied = limits or KeyLimits()
    row = VirtualApiKey(
        org_id=project.org_id,
        project_id=project.id,
        name=name,
        key_prefix=key_prefix(secret),
        key_hash=hash_key(secret),
        scopes=scopes,
        expires_at=expires_at,
        rate_limit_rpm=applied.rate_limit_rpm,
        rate_limit_tpm=applied.rate_limit_tpm,
        max_concurrent_requests=applied.max_concurrent_requests,
    )
    db.add(row)
    db.flush()
    return row, secret


def _no_store(response: Response) -> None:
    # A response that carries a secret must not be kept by a browser or a proxy.
    response.headers["Cache-Control"] = "no-store"


@router.get(
    "/projects/{project_id}/keys",
    response_model=KeyList,
    summary="The project's virtual API keys",
    description="Never includes a key's secret. Revoked and expired keys are listed too.",
    responses=COMMON_ERRORS,
)
def list_keys(
    project_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
    status: Annotated[KeyStatus | None, Query()] = None,
) -> KeyList:
    project, _ = authorize_project(db, auth, project_id, Permission.KEYS_READ)
    rows = db.scalars(
        select(VirtualApiKey)
        .where(VirtualApiKey.project_id == project.id)
        .order_by(VirtualApiKey.created_at.desc(), VirtualApiKey.id)
    ).all()
    visible = [r for r in rows if status is None or _status(r, now) == status]
    page = visible[offset : offset + limit]
    return KeyList(
        data=[_out(r, now) for r in page], limit=limit, offset=offset, total=len(visible)
    )


@router.post(
    "/projects/{project_id}/keys",
    status_code=201,
    response_model=KeyCreated,
    summary="Create a virtual API key",
    description="The response carries the key in `secret`, once. Store it now: it is not "
    "kept and cannot be shown again.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "Too many active keys in the project"},
    },
)
def create_key(
    project_id: UUID, body: KeyCreate, auth: Auth, db: Db, now: Now, response: Response
) -> KeyCreated:
    project, _ = authorize_project(db, auth, project_id, Permission.KEYS_CREATE)
    expires_at = _check_expiry(body.expires_at, now)
    if _active_count(db, project, now) >= MAX_ACTIVE_KEYS_PER_PROJECT:
        raise ApiError(
            ErrorCode.CONFLICT,
            f"A project may have up to {MAX_ACTIVE_KEYS_PER_PROJECT} active keys; "
            "revoke one you no longer use.",
        )
    row, secret = _issue(
        db, project=project, name=body.name, scopes=list(body.scopes), expires_at=expires_at
    )
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="key.created",
        subject=f"key:{row.id}",
        metadata={
            "name": row.name,
            "key_prefix": row.key_prefix,
            "scopes": list(body.scopes),
            "expires_at": None if expires_at is None else expires_at.isoformat(),
        },
    )
    db.commit()
    _no_store(response)
    return KeyCreated(**_out(row, now).model_dump(), secret=secret)


@router.post(
    "/projects/{project_id}/keys/{key_id}/rotate",
    status_code=201,
    response_model=KeyCreated,
    summary="Replace a key with a new one",
    description="Issues a new key with the same name and scope, shown once, and lets the old "
    "one keep working for `grace_seconds` so clients can switch over (0 revokes it now). "
    "Needs the permission to revoke keys.",
    responses=COMMON_ERRORS,
)
def rotate_key(
    project_id: UUID,
    key_id: UUID,
    body: KeyRotate,
    auth: Auth,
    db: Db,
    now: Now,
    response: Response,
) -> KeyCreated:
    project, _ = authorize_project(db, auth, project_id, Permission.KEYS_REVOKE)
    old = _find(db, project, key_id)
    if _status(old, now) != "active":
        raise ApiError(ErrorCode.CONFLICT, "Only an active key can be rotated.")

    new, secret = _issue(
        db,
        project=project,
        name=old.name,
        scopes=list(old.scopes),
        expires_at=None if old.expires_at is None else _aware(old.expires_at),
        limits=_limits(old),  # a rotation never lifts a key's limits
    )
    if body.grace_seconds == 0:
        old.revoked_at = now
    else:
        cutoff = now + timedelta(seconds=body.grace_seconds)
        # A grace period never extends a key that was due to expire sooner.
        if old.expires_at is None or _aware(old.expires_at) > cutoff:
            old.expires_at = cutoff
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="key.rotated",
        subject=f"key:{old.id}",
        metadata={
            "replaced_by": str(new.id),
            "key_prefix": new.key_prefix,
            "grace_seconds": body.grace_seconds,
        },
    )
    db.commit()
    _no_store(response)
    return KeyCreated(**_out(new, now).model_dump(), secret=secret)


@router.delete(
    "/projects/{project_id}/keys/{key_id}",
    status_code=204,
    summary="Revoke a key",
    description="Takes effect on the next request. Revoking a revoked key is a no-op.",
    responses=COMMON_ERRORS,
)
def revoke_key(project_id: UUID, key_id: UUID, auth: Auth, db: Db, now: Now) -> None:
    project, _ = authorize_project(db, auth, project_id, Permission.KEYS_REVOKE)
    key = _find(db, project, key_id)
    if key.revoked_at is None:
        key.revoked_at = now
        audit.record(
            db,
            org_id=project.org_id,
            project_id=project.id,
            actor=audit.actor_for_user(auth.user.id),
            event="key.revoked",
            subject=f"key:{key.id}",
            metadata={"key_prefix": key.key_prefix},
        )
        db.commit()


@router.put(
    "/projects/{project_id}/keys/{key_id}/limits",
    response_model=KeyOut,
    summary="Set a key's rate and concurrency limits",
    description="Replaces all three limits; `null` removes one. Takes effect on the key's "
    "next request. Needs the permission to manage limits (owners and administrators).",
    responses=COMMON_ERRORS,
)
def set_key_limits(
    project_id: UUID, key_id: UUID, body: KeyLimits, auth: Auth, db: Db, now: Now
) -> KeyOut:
    project, _ = authorize_project(db, auth, project_id, Permission.LIMITS_MANAGE)
    key = _find(db, project, key_id)
    if _status(key, now) == "revoked":
        raise ApiError(ErrorCode.CONFLICT, "A revoked key cannot be changed.")
    before = _limits(key)
    if before != body:
        key.rate_limit_rpm = body.rate_limit_rpm
        key.rate_limit_tpm = body.rate_limit_tpm
        key.max_concurrent_requests = body.max_concurrent_requests
        audit.record(
            db,
            org_id=project.org_id,
            project_id=project.id,
            actor=audit.actor_for_user(auth.user.id),
            event="key.limits_updated",
            subject=f"key:{key.id}",
            metadata={
                "key_prefix": key.key_prefix,
                "before": before.model_dump(),
                "after": body.model_dump(),
            },
        )
        db.commit()
    return _out(key, now)
