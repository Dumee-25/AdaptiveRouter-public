"""FastAPI dependencies: the database session, who is calling, what they may do.

Tenant isolation lives here and is deliberately boring: the organization of a
request is *derived from the resource it names* and then checked against the
caller's memberships. An organization id in a body is never trusted by itself.
Not being a member of the owning organization is ``NOT_FOUND``, the same answer
as a resource that does not exist, so ids cannot be probed across tenants.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from tenax_security.lab_data import LabDataSealer
from tenax_security.vault import CredentialSealer

from app.connect import UpstreamProber
from app.errors import ApiError, ErrorCode, forbidden, not_found
from app.identity.passwords import PasswordService
from app.identity.rbac import Permission, Role, can
from app.identity.sessions import CSRF_HEADER, SESSION_COOKIE, csrf_matches, resolve_session
from app.lab.gateway import LabGateway
from app.models import OrganizationMembership, Project, User, UserSession
from app.settings import Settings

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_db(request: Request) -> Iterator[Session]:
    """One session per request. Handlers commit explicitly; anything else is rolled back."""
    with Session(request.app.state.engine, expire_on_commit=False) as db:
        yield db


def get_passwords(request: Request) -> PasswordService:
    passwords: PasswordService = request.app.state.passwords
    return passwords


def get_sealer(request: Request) -> CredentialSealer:
    sealer: CredentialSealer = request.app.state.sealer
    return sealer


def get_prober(request: Request) -> UpstreamProber:
    prober: UpstreamProber = request.app.state.prober
    return prober


def get_lab_gateway(request: Request) -> LabGateway:
    gateway: LabGateway = request.app.state.lab_gateway
    return gateway


def get_lab_sealer(request: Request) -> LabDataSealer | None:
    sealer: LabDataSealer | None = request.app.state.lab_sealer
    return sealer


def get_now(request: Request) -> datetime:
    now: datetime = request.app.state.clock()
    return now


SettingsDep = Annotated[Settings, Depends(get_settings)]
Db = Annotated[Session, Depends(get_db)]
Passwords = Annotated[PasswordService, Depends(get_passwords)]
Sealer = Annotated[CredentialSealer, Depends(get_sealer)]
Prober = Annotated[UpstreamProber, Depends(get_prober)]
Now = Annotated[datetime, Depends(get_now)]
LabGatewayDep = Annotated[LabGateway, Depends(get_lab_gateway)]
LabSealer = Annotated[LabDataSealer | None, Depends(get_lab_sealer)]


@dataclass(frozen=True, slots=True)
class AuthContext:
    user: User
    session: UserSession
    # The raw cookie value, kept to derive the CSRF token and to revoke on sign-out.
    token: str


def current_auth(request: Request, db: Db, settings: SettingsDep, now: Now) -> AuthContext:
    """The signed-in user, or 401. Cookie-authenticated changes also need the CSRF token."""
    token = request.cookies.get(SESSION_COOKIE)
    resolved = (
        resolve_session(db, token, now=now, idle_seconds=settings.session_idle_seconds)
        if token
        else None
    )
    if token is None or resolved is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Not signed in.")

    if request.method not in _SAFE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None and origin.rstrip("/") not in settings.allowed_origins:
            raise forbidden("The request origin is not allowed.")
        if not csrf_matches(token, request.headers.get(CSRF_HEADER)):
            raise forbidden("The CSRF token is missing or invalid.")

    session_row, user = resolved
    db.commit()  # persists last_seen_at, which resolve_session may have refreshed
    return AuthContext(user=user, session=session_row, token=token)


Auth = Annotated[AuthContext, Depends(current_auth)]


# --- authorization --------------------------------------------------------------------------


def role_in(db: Session, user_id: UUID, org_id: UUID) -> Role | None:
    membership = db.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.org_id == org_id, OrganizationMembership.user_id == user_id
        )
    )
    return None if membership is None else Role(membership.role)


def authorize_org(
    db: Session, auth: AuthContext, org_id: UUID, permission: Permission | None = None
) -> Role:
    """The caller's role in the organization, or NOT_FOUND (not a member) / FORBIDDEN."""
    role = role_in(db, auth.user.id, org_id)
    if role is None:
        raise not_found("organization")
    if permission is not None and not can(role, permission):
        raise forbidden()
    return role


def authorize_project(
    db: Session, auth: AuthContext, project_id: UUID, permission: Permission | None = None
) -> tuple[Project, Role]:
    project = db.get(Project, project_id)
    if project is None:
        raise not_found("project")
    try:
        role = authorize_org(db, auth, project.org_id, permission)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:  # say "project", not "organization"
            raise not_found("project") from exc
        raise
    return project, role


def member_org_ids(db: Session, user_id: UUID) -> list[UUID]:
    return list(
        db.scalars(
            select(OrganizationMembership.org_id).where(OrganizationMembership.user_id == user_id)
        )
    )
