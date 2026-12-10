"""Project model aliases: the names a project's clients and policies use (SPEC.md 3.1, 5.4).

An alias is a project's stable name for one or more of its organization's
deployments, in priority order. Policies list aliases, an explicit ``model`` names
one, and the router resolves each to its primary (lowest priority number)
approved, enabled deployment. Because the mapping is per project, two projects
can name the same deployment differently, and one organization's deployments can
never be reached through another's alias: the composite foreign keys make that
unrepresentable, and this module refuses it with a plain "not found".
"""

import re
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app import audit
from app.api.v1.common import StrictModel
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, authorize_project
from app.identity.rbac import Permission
from app.models import AliasDeployment, Deployment, ModelAlias

router = APIRouter(prefix="/api/v1", tags=["connect"])

_ALIAS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


class AliasTarget(StrictModel):
    deployment_id: UUID
    # Lower is preferred. Targets with equal priority are ordered by name.
    priority: int = Field(default=0, ge=0, le=1000)


class AliasSet(StrictModel):
    deployments: list[AliasTarget] = Field(min_length=1, max_length=20)
    status: str = Field(default="active", pattern="^(active|disabled)$")


class AliasTargetOut(BaseModel):
    deployment_id: UUID
    deployment_name: str
    priority: int
    approval_status: str


class AliasOut(BaseModel):
    alias: str
    status: str
    deployments: list[AliasTargetOut]


class AliasList(BaseModel):
    data: list[AliasOut]


def _alias_out(db: Db, alias: ModelAlias) -> AliasOut:
    rows = db.execute(
        select(AliasDeployment, Deployment.name)
        .join(Deployment, Deployment.id == AliasDeployment.deployment_id)
        .where(AliasDeployment.alias_id == alias.id)
        .order_by(AliasDeployment.priority, Deployment.name)
    ).all()
    return AliasOut(
        alias=alias.alias,
        status=alias.status,
        deployments=[
            AliasTargetOut(
                deployment_id=link.deployment_id,
                deployment_name=name,
                priority=link.priority,
                approval_status=link.approval_status,
            )
            for link, name in rows
        ],
    )


@router.get(
    "/projects/{project_id}/aliases",
    response_model=AliasList,
    summary="The project's model aliases",
    responses=COMMON_ERRORS,
)
def list_aliases(project_id: UUID, auth: Auth, db: Db) -> AliasList:
    project, _ = authorize_project(db, auth, project_id, Permission.DEPLOYMENTS_READ)
    aliases = db.scalars(
        select(ModelAlias).where(ModelAlias.project_id == project.id).order_by(ModelAlias.alias)
    ).all()
    return AliasList(data=[_alias_out(db, a) for a in aliases])


@router.put(
    "/projects/{project_id}/aliases/{alias}",
    response_model=AliasOut,
    summary="Create or replace an alias",
    description="Replaces the alias's targets. Every target must be a deployment of the "
    "project's organization.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "Duplicate target"},
    },
)
def put_alias(project_id: UUID, alias: str, body: AliasSet, auth: Auth, db: Db) -> AliasOut:
    project, _ = authorize_project(db, auth, project_id, Permission.ALIASES_MANAGE)
    if _ALIAS.fullmatch(alias) is None:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            "Invalid request. alias: lowercase letters, digits, . _ and -, up to 63 characters",
        )
    ids = [target.deployment_id for target in body.deployments]
    if len(set(ids)) != len(ids):
        raise ApiError(ErrorCode.CONFLICT, "A deployment may appear once per alias.")
    owned = set(
        db.scalars(
            select(Deployment.id).where(Deployment.org_id == project.org_id, Deployment.id.in_(ids))
        )
    )
    if owned != set(ids):  # someone else's deployment reads as not found
        raise not_found("deployment")

    model_alias = db.scalar(
        select(ModelAlias).where(ModelAlias.project_id == project.id, ModelAlias.alias == alias)
    )
    created = model_alias is None
    if model_alias is None:
        model_alias = ModelAlias(org_id=project.org_id, project_id=project.id, alias=alias)
        db.add(model_alias)
        db.flush()
    model_alias.status = body.status
    db.execute(delete(AliasDeployment).where(AliasDeployment.alias_id == model_alias.id))
    db.flush()
    for target in body.deployments:
        db.add(
            AliasDeployment(
                alias_id=model_alias.id,
                deployment_id=target.deployment_id,
                org_id=project.org_id,
                project_id=project.id,
                priority=target.priority,
                approval_status="approved",
            )
        )
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="alias.created" if created else "alias.updated",
        subject=f"alias:{alias}",
        metadata={"deployments": [str(i) for i in ids]},
    )
    db.commit()
    return _alias_out(db, model_alias)


@router.delete(
    "/projects/{project_id}/aliases/{alias}",
    status_code=204,
    summary="Remove an alias",
    responses=COMMON_ERRORS,
)
def delete_alias(project_id: UUID, alias: str, auth: Auth, db: Db) -> None:
    project, _ = authorize_project(db, auth, project_id, Permission.ALIASES_MANAGE)
    model_alias = db.scalar(
        select(ModelAlias).where(ModelAlias.project_id == project.id, ModelAlias.alias == alias)
    )
    if model_alias is None:
        raise not_found("alias")
    db.execute(delete(AliasDeployment).where(AliasDeployment.alias_id == model_alias.id))
    db.delete(model_alias)
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="alias.deleted",
        subject=f"alias:{alias}",
    )
    db.commit()
