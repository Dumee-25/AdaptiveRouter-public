"""The organization's audit log (SPEC.md sections 10.8 and 13.2).

Credential changes, key issue and revocation, policy changes, access grants and
sign-in lockouts are recorded as they happen, with who did it and to what. This
is the read side: newest first, for the people who may see it. Events hold
identifiers and versions, never secrets or request content, so what is shown is
exactly what is stored.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset
from app.errors import COMMON_ERRORS
from app.identity.deps import Auth, Db, authorize_org
from app.identity.rbac import Permission
from app.models import AuditEvent, Project, User

router = APIRouter(prefix="/api/v1", tags=["audit"])

_USER_ACTOR = "user:"


class AuditEventOut(BaseModel):
    id: UUID
    occurred_at: datetime
    # "user:<id>", or "seed" / "system" for things nobody signed in to do.
    actor: str
    # The person's e-mail when the actor is a user who still exists.
    actor_label: str | None
    event: str
    subject: str
    project_id: UUID | None
    project_name: str | None
    metadata: dict[str, Any]


class AuditEventList(BaseModel):
    data: list[AuditEventOut]
    limit: int
    offset: int
    total: int


def _user_id(actor: str) -> UUID | None:
    if not actor.startswith(_USER_ACTOR):
        return None
    try:
        return UUID(actor[len(_USER_ACTOR) :])
    except ValueError:
        return None


@router.get(
    "/organizations/{org_id}/audit-events",
    response_model=AuditEventList,
    summary="The organization's audit log, newest first",
    responses=COMMON_ERRORS,
)
def list_audit_events(
    org_id: UUID,
    auth: Auth,
    db: Db,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
    project_id: Annotated[UUID | None, Query()] = None,
    event_prefix: Annotated[
        str | None,
        Query(max_length=50, pattern="^[a-z_.]+$", description="For example `key.` or `policy.`"),
    ] = None,
) -> AuditEventList:
    authorize_org(db, auth, org_id, Permission.AUDIT_READ)
    where = [AuditEvent.org_id == org_id]
    if project_id is not None:
        where.append(AuditEvent.project_id == project_id)
    if event_prefix:
        where.append(AuditEvent.event.startswith(event_prefix, autoescape=True))

    total = db.scalar(select(func.count()).select_from(AuditEvent).where(*where)) or 0
    rows = db.scalars(
        select(AuditEvent)
        .where(*where)
        .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id)
        .limit(limit)
        .offset(offset)
    ).all()

    user_ids = {uid for row in rows if (uid := _user_id(row.actor)) is not None}
    emails = (
        {
            user_id: email
            for user_id, email in db.execute(
                select(User.id, User.email).where(User.id.in_(user_ids))
            ).all()
        }
        if user_ids
        else {}
    )
    project_ids = {row.project_id for row in rows if row.project_id is not None}
    names = (
        {
            pid: name
            for pid, name in db.execute(
                select(Project.id, Project.name).where(
                    Project.id.in_(project_ids), Project.org_id == org_id
                )
            ).all()
        }
        if project_ids
        else {}
    )
    return AuditEventList(
        data=[
            AuditEventOut(
                id=row.id,
                occurred_at=row.occurred_at,
                actor=row.actor,
                actor_label=emails.get(uid) if (uid := _user_id(row.actor)) is not None else None,
                event=row.event,
                subject=row.subject,
                project_id=row.project_id,
                project_name=names.get(row.project_id) if row.project_id is not None else None,
                metadata=row.event_metadata,
            )
            for row in rows
        ],
        limit=limit,
        offset=offset,
        total=total,
    )
