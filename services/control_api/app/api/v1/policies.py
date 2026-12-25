"""Routing policies over HTTP (SPEC.md sections 9 and 11.2).

A policy is a named, versioned document. Publishing adds an immutable version;
what *serves* is a pointer (the policy's active version), and the project's
default policy and shadow version are pointers too. So "rolling back" is moving
a pointer, every move is an audit event, and a published document is never
edited. These routes are the signed-in, role-checked face of
``app.policies``, which the operator tool and the development seed also use.

What a policy may name (aliases, vendors, regions, evaluation sets) is checked
against *this project's* catalog when it is validated or published, so a
document cannot refer to another tenant's deployments.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from adaptive_router import Issue, parse_and_validate
from fastapi import APIRouter, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import audit, policies
from app.api.v1.common import StrictModel
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, authorize_project
from app.identity.rbac import Permission
from app.models import Project, RoutingPolicy, RoutingPolicyVersion

router = APIRouter(prefix="/api/v1", tags=["policies"])

# Versions listed per policy, newest first. Older ones stay reachable by number.
MAX_VERSIONS_LISTED = 100
# Issues named in an error message (the full list comes from the validate endpoint).
MAX_ISSUES_IN_MESSAGE = 8


# --- request and response models ----------------------------------------------------------


class PolicyBody(StrictModel):
    """A policy document (SPEC.md section 9.2), exactly as it would be published."""

    document: dict[str, Any]


class DefaultPolicyBody(StrictModel):
    policy: str


class ShadowBody(StrictModel):
    policy: str
    version: int


class IssueOut(BaseModel):
    path: str
    code: str
    message: str


class ValidationOut(BaseModel):
    ok: bool
    errors: list[IssueOut]
    warnings: list[IssueOut]


class PublishedOut(BaseModel):
    name: str
    version: int
    document_hash: str
    # False when the document was identical to the latest version: nothing was added.
    created: bool
    warnings: list[IssueOut]


class VersionOut(BaseModel):
    version: int
    document_hash: str
    published_by: str
    published_at: datetime
    active: bool
    shadow: bool


class VersionDetail(VersionOut):
    document: dict[str, Any]


class PolicyOut(BaseModel):
    name: str
    default: bool
    active_version: int | None
    latest_version: int
    created_at: datetime
    versions: list[VersionOut]


class ShadowOut(BaseModel):
    policy: str
    version: int


class PolicyList(BaseModel):
    # The policy used when a request names none; null if the project has none.
    default_policy: str | None
    # The version evaluated in observe mode, which never changes what is served.
    shadow: ShadowOut | None
    data: list[PolicyOut]


# --- helpers ---------------------------------------------------------------------------------


def _issues(items: tuple[Issue, ...]) -> list[IssueOut]:
    return [IssueOut(path=i.path, code=i.code, message=i.message) for i in items]


def _summary(report_errors: tuple[Issue, ...]) -> str:
    shown = [f"{i.path}: {i.code}" for i in report_errors[:MAX_ISSUES_IN_MESSAGE]]
    more = len(report_errors) - len(shown)
    suffix = f" (and {more} more; POST /policies/validate lists them all)" if more > 0 else ""
    return "The policy is not valid. " + "; ".join(shown) + suffix


def _from_lifecycle(exc: policies.PolicyError) -> ApiError:
    """Lifecycle failures as the contract's errors, with the policy's own message."""
    if isinstance(exc, policies.PolicyNotFound):
        return ApiError(ErrorCode.NOT_FOUND, "No such policy.")
    if isinstance(exc, policies.PolicyVersionNotFound):
        return ApiError(ErrorCode.NOT_FOUND, "No such policy version.")
    if isinstance(exc, policies.PolicyStateError):
        return ApiError(ErrorCode.CONFLICT, str(exc))
    return ApiError(ErrorCode.INVALID_REQUEST, str(exc))


def _policy_out(db: Db, project: Project, policy: RoutingPolicy) -> PolicyOut:
    versions = db.scalars(
        select(RoutingPolicyVersion)
        .where(
            RoutingPolicyVersion.policy_id == policy.id,
            RoutingPolicyVersion.project_id == project.id,
        )
        .order_by(RoutingPolicyVersion.version.desc())
    ).all()
    active_number = next((v.version for v in versions if v.id == policy.active_version_id), None)
    shadow_id = project.shadow_policy_version_id
    return PolicyOut(
        name=policy.name,
        default=project.default_policy_id == policy.id,
        active_version=active_number,
        latest_version=versions[0].version if versions else 0,
        created_at=policy.created_at,
        versions=[
            VersionOut(
                version=v.version,
                document_hash=v.document_hash,
                published_by=v.published_by,
                published_at=v.published_at,
                active=v.id == policy.active_version_id,
                shadow=v.id == shadow_id,
            )
            for v in versions[:MAX_VERSIONS_LISTED]
        ],
    )


def _find_policy(db: Db, project: Project, name: str) -> RoutingPolicy:
    policy = db.scalar(
        select(RoutingPolicy).where(
            RoutingPolicy.project_id == project.id, RoutingPolicy.name == name
        )
    )
    if policy is None:
        raise not_found("policy")
    return policy


def _routing_state(db: Db, project: Project) -> PolicyList:
    rows = db.scalars(
        select(RoutingPolicy)
        .where(RoutingPolicy.project_id == project.id)
        .order_by(RoutingPolicy.name)
    ).all()
    default_name = next((p.name for p in rows if p.id == project.default_policy_id), None)
    shadow: ShadowOut | None = None
    if project.shadow_policy_version_id is not None:
        version = db.get(RoutingPolicyVersion, project.shadow_policy_version_id)
        owner = None if version is None else db.get(RoutingPolicy, version.policy_id)
        if version is not None and owner is not None and owner.project_id == project.id:
            shadow = ShadowOut(policy=owner.name, version=version.version)
    return PolicyList(
        default_policy=default_name,
        shadow=shadow,
        data=[_policy_out(db, project, policy) for policy in rows],
    )


def _actor(auth: Auth) -> str:
    return audit.actor_for_user(auth.user.id)


# --- read -----------------------------------------------------------------------------------


@router.get(
    "/projects/{project_id}/policies",
    response_model=PolicyList,
    summary="The project's routing policies and what is in force",
    responses=COMMON_ERRORS,
)
def list_policies(project_id: UUID, auth: Auth, db: Db) -> PolicyList:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_READ)
    return _routing_state(db, project)


@router.get(
    "/projects/{project_id}/policies/{name}",
    response_model=PolicyOut,
    summary="One policy and its versions",
    responses=COMMON_ERRORS,
)
def get_policy(project_id: UUID, name: str, auth: Auth, db: Db) -> PolicyOut:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_READ)
    return _policy_out(db, project, _find_policy(db, project, name))


@router.get(
    "/projects/{project_id}/policies/{name}/versions/{version}",
    response_model=VersionDetail,
    summary="A published version and its document",
    responses=COMMON_ERRORS,
)
def get_version(project_id: UUID, name: str, version: int, auth: Auth, db: Db) -> VersionDetail:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_READ)
    policy = _find_policy(db, project, name)
    row = db.scalar(
        select(RoutingPolicyVersion).where(
            RoutingPolicyVersion.policy_id == policy.id,
            RoutingPolicyVersion.project_id == project.id,
            RoutingPolicyVersion.version == version,
        )
    )
    if row is None:
        raise not_found("policy version")
    return VersionDetail(
        version=row.version,
        document_hash=row.document_hash,
        published_by=row.published_by,
        published_at=row.published_at,
        active=row.id == policy.active_version_id,
        shadow=row.id == project.shadow_policy_version_id,
        document=row.document,
    )


# --- validate and publish -----------------------------------------------------------------


@router.post(
    "/projects/{project_id}/policies/validate",
    response_model=ValidationOut,
    summary="Check a policy document without publishing it",
    description="Always answers 200 with the report: `ok` is false when there are errors. "
    "Warnings (for example a quality gate no deployment passes yet) do not block publishing.",
    responses=COMMON_ERRORS,
)
def validate_policy(project_id: UUID, body: PolicyBody, auth: Auth, db: Db) -> ValidationOut:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_VALIDATE)
    context = policies.build_context(db, project=project, document=body.document)
    _, report = parse_and_validate(body.document, context)
    return ValidationOut(
        ok=report.ok, errors=_issues(report.errors), warnings=_issues(report.warnings)
    )


@router.post(
    "/projects/{project_id}/policies",
    response_model=PublishedOut,
    summary="Publish a policy document as the next version",
    description="Adds an immutable version; it does not change what serves until it is "
    "activated. A document identical to the latest version is not added again (200, "
    "`created: false`). An invalid document is a 400 naming the paths and codes.",
    responses={
        **COMMON_ERRORS,
        201: {"model": PublishedOut, "description": "A new version was added"},
    },
)
def publish_policy(
    project_id: UUID, body: PolicyBody, auth: Auth, db: Db, response: Response
) -> PublishedOut:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    try:
        published = policies.publish_policy(
            db, project=project, document=body.document, published_by=_actor(auth)
        )
    except policies.PolicyValidationError as exc:
        db.rollback()
        raise ApiError(ErrorCode.INVALID_REQUEST, _summary(exc.report.errors)) from exc
    try:
        db.commit()
    except IntegrityError as exc:  # two publishes raced for the same version number
        db.rollback()
        raise ApiError(
            ErrorCode.CONFLICT, "Another version was published at the same time; try again."
        ) from exc
    response.status_code = 201 if published.created else 200
    return PublishedOut(
        name=published.name,
        version=published.version,
        document_hash=published.document_hash,
        created=published.created,
        warnings=_issues(published.warnings),
    )


# --- pointers ---------------------------------------------------------------------------------


@router.post(
    "/projects/{project_id}/policies/{name}/versions/{version}/activate",
    response_model=PolicyOut,
    summary="Make a version the one new requests use",
    description="Takes effect on the next request, with no restart. Activating an earlier "
    "version is how a change is rolled back.",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "Not possible now"}},
)
def activate_version(project_id: UUID, name: str, version: int, auth: Auth, db: Db) -> PolicyOut:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    try:
        policies.activate_version(
            db, project=project, policy_name=name, version=version, actor=_actor(auth)
        )
    except policies.PolicyError as exc:
        db.rollback()
        raise _from_lifecycle(exc) from exc
    db.commit()
    return _policy_out(db, project, _find_policy(db, project, name))


@router.post(
    "/projects/{project_id}/policies/{name}/rollback",
    response_model=PolicyOut,
    summary="Re-activate the version before the active one",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "Not possible now"}},
)
def rollback_policy(project_id: UUID, name: str, auth: Auth, db: Db) -> PolicyOut:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    try:
        policies.rollback(db, project=project, policy_name=name, actor=_actor(auth))
    except policies.PolicyError as exc:
        db.rollback()
        raise _from_lifecycle(exc) from exc
    db.commit()
    return _policy_out(db, project, _find_policy(db, project, name))


@router.put(
    "/projects/{project_id}/default-policy",
    response_model=PolicyList,
    summary="Set the policy used when a request names none",
    description="The policy must have an active version.",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "Not possible now"}},
)
def set_default_policy(project_id: UUID, body: DefaultPolicyBody, auth: Auth, db: Db) -> PolicyList:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    try:
        policies.set_default_policy(
            db, project=project, policy_name=body.policy, actor=_actor(auth)
        )
    except policies.PolicyError as exc:
        db.rollback()
        raise _from_lifecycle(exc) from exc
    db.commit()
    return _routing_state(db, project)


@router.put(
    "/projects/{project_id}/shadow-policy",
    response_model=PolicyList,
    summary="Choose the version evaluated in observe mode",
    description="Observe mode records what this version would have chosen next to what was "
    "served. It never changes the response, and makes no upstream call unless live shadow is "
    "approved for that version (`PUT /projects/{project_id}/live-shadow`). Moving the shadow "
    "policy ends such an approval.",
    responses=COMMON_ERRORS,
)
def set_shadow(project_id: UUID, body: ShadowBody, auth: Auth, db: Db) -> PolicyList:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    try:
        policies.set_shadow_version(
            db, project=project, policy_name=body.policy, version=body.version, actor=_actor(auth)
        )
    except policies.PolicyError as exc:
        db.rollback()
        raise _from_lifecycle(exc) from exc
    db.commit()
    return _routing_state(db, project)


@router.delete(
    "/projects/{project_id}/shadow-policy",
    response_model=PolicyList,
    summary="Stop observe mode",
    responses=COMMON_ERRORS,
)
def clear_shadow(project_id: UUID, auth: Auth, db: Db) -> PolicyList:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    policies.clear_shadow(db, project=project, actor=_actor(auth))
    db.commit()
    return _routing_state(db, project)
