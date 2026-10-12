"""Organizations and their members (SPEC.md sections 11.1, 13.1).

Whoever creates an organization is its first owner. Membership is by role and
checked on every request; there is no way to name another organization's
resource and have it answer differently from one that does not exist.

Adding a member needs an existing account, so a person must sign up first. The
cost is that an administrator can tell whether an e-mail has an account; that is
the trade-off for not building an invitation flow before there is mail to send.
"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel, normalize_email
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, forbidden, not_found
from app.identity.deps import Auth, Db, authorize_org
from app.identity.rbac import Permission, Role, may_assign, may_remove
from app.models import Organization, OrganizationMembership, User

router = APIRouter(prefix="/api/v1", tags=["organizations"])

_LAST_OWNER = "An organization needs at least one owner."


class OrganizationOut(BaseModel):
    id: UUID
    name: str
    status: str
    # The caller's role in it.
    role: str
    created_at: datetime


class OrganizationList(BaseModel):
    data: list[OrganizationOut]
    limit: int
    offset: int
    total: int


class OrganizationCreate(StrictModel):
    name: str = Field(min_length=1, max_length=200)


class MemberOut(BaseModel):
    user_id: UUID
    email: str
    display_name: str | None
    role: Role
    joined_at: datetime


class MemberList(BaseModel):
    data: list[MemberOut]
    limit: int
    offset: int
    total: int


class MemberAdd(StrictModel):
    email: str = Field(max_length=320)
    role: Role


class MemberUpdate(StrictModel):
    role: Role


def _organization_out(org: Organization, role: str) -> OrganizationOut:
    return OrganizationOut(
        id=org.id, name=org.name, status=org.status, role=role, created_at=org.created_at
    )


def _member_out(user: User, membership: OrganizationMembership) -> MemberOut:
    return MemberOut(
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=Role(membership.role),
        joined_at=membership.created_at,
    )


@router.get(
    "/organizations",
    response_model=OrganizationList,
    summary="The organizations you belong to",
    responses=COMMON_ERRORS,
)
def list_organizations(
    auth: Auth, db: Db, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> OrganizationList:
    base = (
        select(Organization, OrganizationMembership.role)
        .join(OrganizationMembership, OrganizationMembership.org_id == Organization.id)
        .where(OrganizationMembership.user_id == auth.user.id)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.execute(
        base.order_by(Organization.name, Organization.id).limit(limit).offset(offset)
    ).all()
    return OrganizationList(
        data=[_organization_out(org, role) for org, role in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.post(
    "/organizations",
    status_code=201,
    response_model=OrganizationOut,
    summary="Create an organization; you become its owner",
    responses=COMMON_ERRORS,
)
def create_organization(body: OrganizationCreate, auth: Auth, db: Db) -> OrganizationOut:
    org = Organization(name=body.name, status="active")
    db.add(org)
    db.flush()
    db.add(OrganizationMembership(org_id=org.id, user_id=auth.user.id, role=Role.OWNER.value))
    audit.record(
        db,
        org_id=org.id,
        actor=audit.actor_for_user(auth.user.id),
        event="organization.created",
        subject=f"organization:{org.id}",
    )
    db.commit()
    return _organization_out(org, Role.OWNER.value)


@router.get(
    "/organizations/{org_id}",
    response_model=OrganizationOut,
    summary="One organization you belong to",
    responses=COMMON_ERRORS,
)
def get_organization(org_id: UUID, auth: Auth, db: Db) -> OrganizationOut:
    role = authorize_org(db, auth, org_id, Permission.ORG_READ)
    org = db.get(Organization, org_id)
    if org is None:  # a membership row without its organization cannot happen
        raise not_found("organization")
    return _organization_out(org, role.value)


# --- members ----------------------------------------------------------------------------------


@router.get(
    "/organizations/{org_id}/members",
    response_model=MemberList,
    summary="The organization's members",
    responses=COMMON_ERRORS,
)
def list_members(
    org_id: UUID, auth: Auth, db: Db, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> MemberList:
    authorize_org(db, auth, org_id, Permission.MEMBERS_READ)
    base = (
        select(User, OrganizationMembership)
        .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
        .where(OrganizationMembership.org_id == org_id)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.execute(base.order_by(User.email).limit(limit).offset(offset)).all()
    return MemberList(
        data=[_member_out(user, membership) for user, membership in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


def _owner_count(db: Db, org_id: UUID) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(OrganizationMembership)
            .where(
                OrganizationMembership.org_id == org_id,
                OrganizationMembership.role == Role.OWNER.value,
            )
        )
        or 0
    )


@router.post(
    "/organizations/{org_id}/members",
    status_code=201,
    response_model=MemberOut,
    summary="Add an existing account to the organization",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "Already a member"},
    },
)
def add_member(org_id: UUID, body: MemberAdd, auth: Auth, db: Db) -> MemberOut:
    actor = authorize_org(db, auth, org_id, Permission.MEMBERS_MANAGE)
    if not may_assign(actor, current=None, new=body.role):
        raise forbidden(f"Your role may not grant the {body.role.value} role.")

    email = normalize_email(body.email)
    user = db.scalar(select(User).where(User.email == email, User.status == "active"))
    if user is None:
        raise not_found("account with that e-mail")
    existing = db.scalar(
        select(OrganizationMembership.id).where(
            OrganizationMembership.org_id == org_id, OrganizationMembership.user_id == user.id
        )
    )
    if existing is not None:
        raise ApiError(ErrorCode.CONFLICT, "That account is already a member.")

    membership = OrganizationMembership(org_id=org_id, user_id=user.id, role=body.role.value)
    db.add(membership)
    audit.record(
        db,
        org_id=org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="member.added",
        subject=f"user:{user.id}",
        metadata={"role": body.role.value},
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "That account is already a member.") from exc
    db.refresh(membership)
    return _member_out(user, membership)


def _target(db: Db, org_id: UUID, user_id: UUID) -> tuple[User, OrganizationMembership]:
    row = db.execute(
        select(User, OrganizationMembership)
        .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
        .where(OrganizationMembership.org_id == org_id, User.id == user_id)
    ).first()
    if row is None:
        raise not_found("member")
    return row[0], row[1]


@router.patch(
    "/organizations/{org_id}/members/{user_id}",
    response_model=MemberOut,
    summary="Change a member's role",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "Last owner"}},
)
def update_member(org_id: UUID, user_id: UUID, body: MemberUpdate, auth: Auth, db: Db) -> MemberOut:
    actor = authorize_org(db, auth, org_id, Permission.MEMBERS_MANAGE)
    user, membership = _target(db, org_id, user_id)
    current = Role(membership.role)
    if not may_assign(actor, current=current, new=body.role):
        raise forbidden("Your role may not make this change.")
    if current is Role.OWNER and body.role is not Role.OWNER and _owner_count(db, org_id) <= 1:
        raise ApiError(ErrorCode.CONFLICT, _LAST_OWNER)

    membership.role = body.role.value
    audit.record(
        db,
        org_id=org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="member.role_changed",
        subject=f"user:{user.id}",
        metadata={"from": current.value, "to": body.role.value},
    )
    db.commit()
    return _member_out(user, membership)


@router.delete(
    "/organizations/{org_id}/members/{user_id}",
    status_code=204,
    summary="Remove a member",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "Last owner"}},
)
def remove_member(org_id: UUID, user_id: UUID, auth: Auth, db: Db) -> None:
    actor = authorize_org(db, auth, org_id, Permission.MEMBERS_MANAGE)
    user, membership = _target(db, org_id, user_id)
    current = Role(membership.role)
    if not may_remove(actor, target=current):
        raise forbidden("Your role may not remove this member.")
    if current is Role.OWNER and _owner_count(db, org_id) <= 1:
        raise ApiError(ErrorCode.CONFLICT, _LAST_OWNER)

    db.delete(membership)
    audit.record(
        db,
        org_id=org_id,
        actor=audit.actor_for_user(auth.user.id),
        event="member.removed",
        subject=f"user:{user.id}",
        metadata={"role": current.value},
    )
    db.commit()
