"""Sign up, sign in, sign out, change password and "who am I" (SPEC.md 11.1 and 11.2).

Sessions are an ``HttpOnly`` cookie holding a random token. Changes made with
the cookie must also present the CSRF token (``x-csrf-token``), which the
sign-in and ``/me`` responses return. A session ends at its expiry or after
``SESSION_IDLE_SECONDS`` without use, whichever is first.

Sign-in does not say whether an e-mail exists: unknown account, wrong password
and disabled account are one answer, and an unknown account costs the same time
as a known one. Repeated failures lock the account for a while, and failures from
one client address are limited whatever the account (ADR 0036). Sign-ups are
limited per address too.

Changing a password ends every other session of that person. There is no e-mail
channel, so there is no self-service reset: an operator resets a forgotten
password with ``python -m app.admin_cli`` (ADR 0036).
"""

from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api.v1.common import StrictModel, normalize_email
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse
from app.identity import throttle
from app.identity.deps import Auth, Db, Now, Passwords, SettingsDep
from app.identity.rbac import ROLE_PERMISSIONS, Role
from app.identity.sessions import (
    SESSION_COOKIE,
    create_session,
    csrf_token_for,
    revoke_other_sessions,
    revoke_session,
    utc,
)
from app.models import Organization, OrganizationMembership, User

router = APIRouter(prefix="/api/v1", tags=["auth"])

_BAD_CREDENTIALS = "Invalid e-mail or password."


class SignupRequest(StrictModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)
    display_name: str | None = Field(default=None, max_length=200)


class LoginRequest(StrictModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)


class PasswordChangeRequest(StrictModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class PasswordChangeOut(BaseModel):
    # How many other sessions of this person were ended.
    other_sessions_revoked: int


class UserOut(BaseModel):
    id: UUID
    email: str
    display_name: str | None


class MembershipOut(BaseModel):
    organization_id: UUID
    organization_name: str
    role: str
    # What the role may do (for example `keys.create`), so a client can offer only what will work.
    # This is a convenience: the server checks every request regardless.
    permissions: list[str]


class SessionOut(BaseModel):
    user: UserOut
    # Send as x-csrf-token with every cookie-authenticated change.
    csrf_token: str
    expires_at: datetime


class MeOut(BaseModel):
    user: UserOut
    memberships: list[MembershipOut]
    csrf_token: str


def user_out(user: User) -> UserOut:
    return UserOut(id=user.id, email=user.email, display_name=user.display_name)


@router.post(
    "/auth/signup",
    status_code=201,
    response_model=UserOut,
    summary="Create an account",
    responses={
        400: {"model": ErrorResponse, "description": "Invalid e-mail or password"},
        403: {"model": ErrorResponse, "description": "Sign-up is disabled"},
        409: {"model": ErrorResponse, "description": "The e-mail is already registered"},
    },
)
def signup(
    body: SignupRequest,
    request: Request,
    db: Db,
    settings: SettingsDep,
    passwords: Passwords,
    now: Now,
) -> UserOut:
    if not settings.signup_allowed:
        raise ApiError(ErrorCode.FORBIDDEN, "Sign-up is disabled.")
    address = throttle.client_address(request, settings)
    retry = throttle.hit(db, throttle.signup_limit(settings), address, now=now)
    if retry is not None:
        raise ApiError(
            ErrorCode.RATE_LIMITED,
            "Too many sign-ups from this address. Try again later.",
            headers={"Retry-After": str(retry)},
        )
    email = normalize_email(body.email)
    _check_password_length(body.password, settings.password_min_length, field="password")
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise ApiError(ErrorCode.CONFLICT, "An account with this e-mail already exists.")

    user = User(
        email=email,
        password_hash=passwords.hash(body.password),
        display_name=body.display_name or None,
        status="active",
        failed_login_count=0,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:  # a concurrent sign-up with the same e-mail
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "An account with this e-mail already exists.") from exc
    return user_out(user)


@router.post(
    "/auth/login",
    response_model=SessionOut,
    summary="Sign in",
    description="Sets the `tenax_session` cookie (`HttpOnly`, `SameSite=Lax`, `Secure` outside "
    "development) and returns the CSRF token for later changes.",
    responses={
        401: {"model": ErrorResponse, "description": "Invalid e-mail or password"},
        429: {
            "model": ErrorResponse,
            "description": "Too many failed attempts for this account or from this address; "
            "try after `Retry-After` seconds",
        },
    },
)
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Db,
    settings: SettingsDep,
    passwords: Passwords,
    now: Now,
) -> SessionOut:
    address = throttle.client_address(request, settings)
    limit = throttle.login_limit(settings)
    retry = throttle.blocked(db, limit, address, now=now)
    if retry is not None:
        raise ApiError(
            ErrorCode.RATE_LIMITED,
            "Too many failed sign-in attempts. Try again later.",
            headers={"Retry-After": str(retry)},
        )
    try:
        email: str | None = normalize_email(body.email)
    except ApiError:
        email = None
    user = db.scalar(select(User).where(User.email == email)) if email else None

    if user is not None and user.locked_until is not None and utc(user.locked_until) > now:
        remaining = max(1, int((utc(user.locked_until) - now).total_seconds()))
        raise ApiError(
            ErrorCode.RATE_LIMITED,
            "Too many failed sign-in attempts. Try again later.",
            headers={"Retry-After": str(remaining)},
        )

    matched = passwords.verify(user.password_hash if user else None, body.password)
    if user is None or not matched or user.status != "active":
        if user is not None:
            user.failed_login_count += 1
            if user.failed_login_count >= settings.login_max_failures:
                user.locked_until = now + timedelta(seconds=settings.login_lock_seconds)
                user.failed_login_count = 0
                memberships = db.scalars(
                    select(OrganizationMembership.org_id).where(
                        OrganizationMembership.user_id == user.id
                    )
                )
                for org_id in memberships:
                    audit.record(
                        db,
                        org_id=org_id,
                        actor=audit.actor_for_user(user.id),
                        event="auth.locked",
                        subject=f"user:{user.id}",
                    )
            db.commit()  # the count must persist although the request fails
        throttle.hit(db, limit, address, now=now)  # commits
        raise ApiError(ErrorCode.UNAUTHORIZED, _BAD_CREDENTIALS)

    user.failed_login_count = 0
    user.locked_until = None
    if passwords.needs_rehash(user.password_hash):
        user.password_hash = passwords.hash(body.password)
    token, session_row = create_session(
        db, user.id, now=now, ttl_seconds=settings.session_ttl_seconds
    )
    db.commit()

    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.cookies_secure,
        samesite="lax",
        path="/",
    )
    return SessionOut(
        user=user_out(user),
        csrf_token=csrf_token_for(token),
        expires_at=utc(session_row.expires_at),
    )


@router.post(
    "/auth/logout",
    status_code=204,
    summary="Sign out",
    responses=COMMON_ERRORS,
)
def logout(auth: Auth, response: Response, db: Db, now: Now) -> Response:
    revoke_session(db, auth.token, now=now)
    db.commit()
    result = Response(status_code=204)
    result.delete_cookie(SESSION_COOKIE, path="/")
    return result


@router.post(
    "/auth/password",
    response_model=PasswordChangeOut,
    summary="Change your password",
    description="Needs the current password. Every other session of yours ends; this one "
    "stays. Recorded in the audit log of each of your organizations.",
    responses={
        **COMMON_ERRORS,
        400: {"model": ErrorResponse, "description": "The new password is too short"},
    },
)
def change_password(
    body: PasswordChangeRequest,
    auth: Auth,
    db: Db,
    settings: SettingsDep,
    passwords: Passwords,
    now: Now,
) -> PasswordChangeOut:
    user = auth.user
    if not passwords.verify(user.password_hash, body.current_password):
        # Not 401: the session is fine, the password is not. Counted like a failed sign-in.
        user.failed_login_count += 1
        if user.failed_login_count >= settings.login_max_failures:
            user.locked_until = now + timedelta(seconds=settings.login_lock_seconds)
            user.failed_login_count = 0
            revoke_other_sessions(db, user.id, keep=None, now=now)
        db.commit()
        raise ApiError(ErrorCode.FORBIDDEN, "Invalid request. current_password: does not match")
    _check_password_length(body.new_password, settings.password_min_length, field="new_password")
    user.password_hash = passwords.hash(body.new_password)
    user.failed_login_count = 0
    revoked = revoke_other_sessions(db, user.id, keep=auth.session.id, now=now)
    for org_id in db.scalars(
        select(OrganizationMembership.org_id).where(OrganizationMembership.user_id == user.id)
    ):
        audit.record(
            db,
            org_id=org_id,
            actor=audit.actor_for_user(user.id),
            event="auth.password_changed",
            subject=f"user:{user.id}",
            metadata={"other_sessions_revoked": revoked},
        )
    db.commit()
    return PasswordChangeOut(other_sessions_revoked=revoked)


def _check_password_length(password: str, minimum: int, *, field: str) -> None:
    if len(password) < minimum:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            f"Invalid request. {field}: must be at least {minimum} characters",
        )


@router.get("/me", response_model=MeOut, summary="The signed-in user", responses=COMMON_ERRORS)
def me(auth: Auth, db: Db) -> MeOut:
    rows = db.execute(
        select(OrganizationMembership, Organization)
        .join(Organization, Organization.id == OrganizationMembership.org_id)
        .where(OrganizationMembership.user_id == auth.user.id)
        .order_by(Organization.name, Organization.id)
    ).all()
    return MeOut(
        user=user_out(auth.user),
        memberships=[
            MembershipOut(
                organization_id=org.id,
                organization_name=org.name,
                role=m.role,
                permissions=sorted(p.value for p in ROLE_PERMISSIONS[Role(m.role)]),
            )
            for m, org in rows
        ],
        csrf_token=csrf_token_for(auth.token),
    )
