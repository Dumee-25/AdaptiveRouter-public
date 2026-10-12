"""Projects (SPEC.md sections 3.1 and 11.1).

A project is an application or environment boundary with its own keys, aliases,
policies and task-class whitelist. It belongs to exactly one organization, and
is reachable only by that organization's members.
"""

import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse
from app.identity.deps import Auth, Db, authorize_org, authorize_project, member_org_ids
from app.identity.rbac import Permission
from app.models import Project

router = APIRouter(prefix="/api/v1", tags=["projects"])

# SPEC.md section 3.1: summarize, classify, extract, code, general.
DEFAULT_TASK_CLASSES = ("general", "summarize", "classify", "extract", "code")
_TASK_CLASS = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _task_class(value: str) -> str:
    if _TASK_CLASS.fullmatch(value) is None or value == "auto":
        raise ValueError("a task class is lowercase letters, digits, - and _, and is not 'auto'")
    return value


TaskClass = Annotated[str, AfterValidator(_task_class)]


class ProjectOut(BaseModel):
    id: UUID
    organization_id: UUID
    name: str
    environment: str
    task_classes: list[str]
    default_policy_id: UUID | None
    created_at: datetime


class ProjectList(BaseModel):
    data: list[ProjectOut]
    limit: int
    offset: int
    total: int


class ProjectCreate(StrictModel):
    organization_id: UUID
    name: str = Field(min_length=1, max_length=200)
    environment: Literal["development", "staging", "production"] = "development"
    task_classes: list[TaskClass] = Field(
        default_factory=lambda: list(DEFAULT_TASK_CLASSES), min_length=1, max_length=32
    )


def project_out(project: Project) -> ProjectOut:
    return ProjectOut(
        id=project.id,
        organization_id=project.org_id,
        name=project.name,
        environment=project.environment,
        task_classes=list(project.task_classes),
        default_policy_id=project.default_policy_id,
        created_at=project.created_at,
    )


@router.get(
    "/projects",
    response_model=ProjectList,
    summary="Projects in the organizations you belong to",
    responses=COMMON_ERRORS,
)
def list_projects(
    auth: Auth,
    db: Db,
    organization_id: Annotated[UUID | None, Query(description="Only this organization")] = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> ProjectList:
    org_ids = member_org_ids(db, auth.user.id)
    if organization_id is not None:
        # A filter on someone else's organization is simply an empty result.
        org_ids = [org_id for org_id in org_ids if org_id == organization_id]
    where = Project.org_id.in_(org_ids)
    total = db.scalar(select(func.count()).select_from(Project).where(where)) or 0
    rows = db.scalars(
        select(Project).where(where).order_by(Project.name, Project.id).limit(limit).offset(offset)
    ).all()
    return ProjectList(data=[project_out(p) for p in rows], limit=limit, offset=offset, total=total)


@router.post(
    "/projects",
    status_code=201,
    response_model=ProjectOut,
    summary="Create a project",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "A project with that name exists"},
    },
)
def create_project(body: ProjectCreate, auth: Auth, db: Db) -> ProjectOut:
    # The organization is checked against the caller's memberships, never trusted.
    authorize_org(db, auth, body.organization_id, Permission.PROJECTS_CREATE)
    if len(set(body.task_classes)) != len(body.task_classes):
        raise ApiError(ErrorCode.INVALID_REQUEST, "Invalid request. task_classes: must be unique")
    if "general" not in body.task_classes:
        body.task_classes.insert(0, "general")  # always valid; the default class

    project = Project(
        org_id=body.organization_id,
        name=body.name,
        environment=body.environment,
        task_classes=body.task_classes,
    )
    db.add(project)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "A project with that name already exists.") from exc
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="project.created",
        subject=f"project:{project.id}",
        metadata={"environment": project.environment},
    )
    db.commit()
    return project_out(project)


@router.get(
    "/projects/{project_id}",
    response_model=ProjectOut,
    summary="One project",
    responses=COMMON_ERRORS,
)
def get_project(project_id: UUID, auth: Auth, db: Db) -> ProjectOut:
    project, _ = authorize_project(db, auth, project_id, Permission.PROJECTS_READ)
    return project_out(project)
