"""Policy canaries over HTTP: start, watch, change the share, promote, stop (ADR 0047).

Starting, changing, promoting and stopping need ``policies.publish``: a canary serves
real requests under another version, which is what activating one does. Anyone who can
read policies can read a canary; cost appears only with ``spend.read``.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from adaptive_router import MAX_PERCENT
from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import audit, canaries
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.canaries import Comparison, Guardrails
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, Now, authorize_project
from app.identity.rbac import Permission, Role, can
from app.insights.common import utc
from app.models import PolicyCanary, Project, RoutingPolicy, RoutingPolicyVersion

router = APIRouter(prefix="/api/v1", tags=["canaries"])

_CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Not possible now"}
}

Percent = Annotated[
    int,
    Field(ge=1, le=MAX_PERCENT, description="The candidate's share of routed requests"),
]


class CanaryCreate(StrictModel):
    candidate_version: int = Field(ge=1, description="A published version of this policy")
    percent: Percent
    guardrails: Guardrails = Field(default_factory=Guardrails)


class CanaryPercent(StrictModel):
    percent: Percent


class CanaryPromote(StrictModel):
    accept_insufficient_evidence: bool = Field(
        default=False,
        description="Promote although an arm has fewer finished requests than the guardrails' "
        "min_samples. A breached guardrail is never accepted.",
    )


class GuardrailsOut(BaseModel):
    """The limits as stored: decimals as text, like every amount this API returns."""

    min_samples: int
    max_failure_rate_increase: str
    max_latency_p95_ratio: str | None
    max_mean_cost_ratio: str | None


class CanaryOut(BaseModel):
    id: UUID
    policy: str
    baseline_version: int
    candidate_version: int
    percent: int
    guardrails: GuardrailsOut
    status: str = Field(description="running, promoted, rolled_back or stopped")
    end_reason: str | None
    created_at: datetime
    stage_started_at: datetime = Field(description="Only requests since then are compared")
    checked_at: datetime | None = Field(description="When the guardrails were last checked")
    candidate_served: bool = Field(
        description="Whether the gateway sends the candidate its share now. False when it "
        "has ended, and while the guardrails have not been checked in the last two minutes"
    )
    ended_at: datetime | None


class CanaryDetail(CanaryOut):
    comparison: Comparison | None = Field(
        description="The arms, from the request ledger: as of now while it runs, as of its "
        "end afterwards. Failures, latency and cost; never answer quality"
    )


class CanaryList(BaseModel):
    data: list[CanaryOut]
    limit: int
    offset: int
    total: int


# --- helpers ----------------------------------------------------------------------------------


def _find_policy(db: Db, project: Project, name: str) -> RoutingPolicy:
    policy = db.scalar(
        select(RoutingPolicy).where(
            RoutingPolicy.project_id == project.id, RoutingPolicy.name == name
        )
    )
    if policy is None:
        raise not_found("policy")
    return policy


def _find(db: Db, project: Project, canary_id: UUID) -> tuple[PolicyCanary, RoutingPolicy]:
    row = db.execute(
        select(PolicyCanary, RoutingPolicy)
        .join(RoutingPolicy, RoutingPolicy.id == PolicyCanary.policy_id)
        .where(PolicyCanary.id == canary_id, PolicyCanary.project_id == project.id)
    ).first()
    if row is None:
        raise not_found("canary")
    canary, policy = row
    return canary, policy


def _fields(db: Db, canary: PolicyCanary, policy: RoutingPolicy, now: datetime) -> CanaryOut:
    numbers = {
        row.id: row.version
        for row in db.execute(
            select(RoutingPolicyVersion.id, RoutingPolicyVersion.version).where(
                RoutingPolicyVersion.id.in_(
                    [canary.baseline_version_id, canary.candidate_version_id]
                )
            )
        )
    }
    return CanaryOut(
        id=canary.id,
        policy=policy.name,
        baseline_version=numbers[canary.baseline_version_id],
        candidate_version=numbers[canary.candidate_version_id],
        percent=canary.percent,
        guardrails=GuardrailsOut.model_validate(canary.guardrails),
        status=canary.status,
        end_reason=canary.end_reason,
        created_at=utc(canary.created_at),
        stage_started_at=utc(canary.stage_started_at),
        checked_at=None if canary.checked_at is None else utc(canary.checked_at),
        candidate_served=canary.status == "running"
        and policy.active_version_id == canary.baseline_version_id
        and canaries.is_watched(canary, now),
        ended_at=None if canary.ended_at is None else utc(canary.ended_at),
    )


def _detail(
    db: Db, canary: PolicyCanary, policy: RoutingPolicy, role: Role, now: datetime
) -> CanaryDetail:
    comparison: Comparison | None = None
    if canary.status == "running":
        comparison = canaries.compare(db, canary, now)
    elif canary.evaluation is not None:
        # What was known when it ended: the ledger's rows age out, this does not.
        comparison = Comparison.model_validate(canary.evaluation)
    if comparison is not None and not can(role, Permission.SPEND_READ):
        comparison.baseline.mean_cost_usd = comparison.candidate.mean_cost_usd = None
        comparison.mean_cost_ratio = None
    return CanaryDetail(**_fields(db, canary, policy, now).model_dump(), comparison=comparison)


def _refused(exc: canaries.CanaryError) -> ApiError:
    if isinstance(exc, canaries.CanaryNotAllowed):
        return ApiError(
            ErrorCode.INVALID_REQUEST,
            f"A canary may not loosen a hard constraint of the active version. {exc}",
        )
    message = str(exc)
    return ApiError(ErrorCode.CONFLICT, message[:1].upper() + message[1:] + ".")


# --- routes -----------------------------------------------------------------------------------


@router.post(
    "/projects/{project_id}/policies/{name}/canaries",
    response_model=CanaryDetail,
    status_code=201,
    summary="Serve a share of the policy's requests under another version",
    description="The candidate is a published version of the same policy whose hard "
    "constraints are at least as strict as the active version's. Requests are assigned by "
    "hash; one that names a deployment is never part of a canary. The candidate is served "
    "from the first guardrail check on, and only while the checks keep running.",
    responses={**COMMON_ERRORS, **_CONFLICT},
)
def start_canary(
    project_id: UUID, name: str, body: CanaryCreate, auth: Auth, db: Db, now: Now
) -> CanaryDetail:
    project, role = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    policy = _find_policy(db, project, name)
    candidate = db.scalar(
        select(RoutingPolicyVersion).where(
            RoutingPolicyVersion.policy_id == policy.id,
            RoutingPolicyVersion.project_id == project.id,
            RoutingPolicyVersion.version == body.candidate_version,
        )
    )
    if candidate is None:
        raise not_found("policy version")
    try:
        canary = canaries.start(
            db,
            project=project,
            policy=policy,
            candidate=candidate,
            percent=body.percent,
            guardrails=body.guardrails,
            actor=audit.actor_for_user(auth.user.id),
            now=now,
        )
        db.commit()
    except canaries.CanaryError as exc:
        db.rollback()
        raise _refused(exc) from exc
    except IntegrityError as exc:  # two starts raced for the one running canary
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "This policy already has a running canary.") from exc
    return _detail(db, canary, policy, role, now)


@router.get(
    "/projects/{project_id}/policies/{name}/canaries",
    response_model=CanaryList,
    summary="The policy's canaries, newest first",
    responses=COMMON_ERRORS,
)
def list_canaries(
    project_id: UUID,
    name: str,
    auth: Auth,
    db: Db,
    now: Now,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> CanaryList:
    project, _ = authorize_project(db, auth, project_id, Permission.POLICIES_READ)
    policy = _find_policy(db, project, name)
    where = PolicyCanary.policy_id == policy.id
    total = db.scalar(select(func.count(PolicyCanary.id)).where(where)) or 0
    rows = db.scalars(
        select(PolicyCanary)
        .where(where)
        .order_by(PolicyCanary.created_at.desc(), PolicyCanary.id)
        .limit(limit)
        .offset(offset)
    )
    return CanaryList(
        data=[_fields(db, row, policy, now) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.get(
    "/projects/{project_id}/canaries/{canary_id}",
    response_model=CanaryDetail,
    summary="One canary and how its two arms compare",
    responses=COMMON_ERRORS,
)
def get_canary(project_id: UUID, canary_id: UUID, auth: Auth, db: Db, now: Now) -> CanaryDetail:
    project, role = authorize_project(db, auth, project_id, Permission.POLICIES_READ)
    canary, policy = _find(db, project, canary_id)
    return _detail(db, canary, policy, role, now)


@router.patch(
    "/projects/{project_id}/canaries/{canary_id}",
    response_model=CanaryDetail,
    summary="Change the candidate's share",
    description="Starts a new stage: the arms are compared from now on only, because the mix "
    "of traffic before and after a change of share may differ.",
    responses={**COMMON_ERRORS, **_CONFLICT},
)
def change_canary(
    project_id: UUID, canary_id: UUID, body: CanaryPercent, auth: Auth, db: Db, now: Now
) -> CanaryDetail:
    project, role = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    canary, policy = _find(db, project, canary_id)
    try:
        canaries.change_percent(
            db,
            project=project,
            policy=policy,
            canary_id=canary_id,
            percent=body.percent,
            actor=audit.actor_for_user(auth.user.id),
            now=now,
        )
    except canaries.CanaryError as exc:
        db.rollback()
        raise _refused(exc) from exc
    db.commit()
    return _detail(db, canary, policy, role, now)


@router.post(
    "/projects/{project_id}/canaries/{canary_id}/promote",
    response_model=CanaryDetail,
    summary="Make the candidate the active version",
    description="Refused (409) when a guardrail is breached, and when either arm has fewer "
    "finished requests than `min_samples` unless `accept_insufficient_evidence` is true.",
    responses={**COMMON_ERRORS, **_CONFLICT},
)
def promote_canary(
    project_id: UUID, canary_id: UUID, body: CanaryPromote, auth: Auth, db: Db, now: Now
) -> CanaryDetail:
    project, role = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    canary, policy = _find(db, project, canary_id)
    try:
        canaries.promote(
            db,
            project=project,
            policy=policy,
            canary_id=canary_id,
            accept_insufficient_evidence=body.accept_insufficient_evidence,
            actor=audit.actor_for_user(auth.user.id),
            now=now,
        )
    except canaries.CanaryError as exc:
        db.rollback()
        raise _refused(exc) from exc
    db.commit()
    return _detail(db, canary, policy, role, now)


@router.post(
    "/projects/{project_id}/canaries/{canary_id}/stop",
    response_model=CanaryDetail,
    summary="End the canary and serve everything with the active version",
    responses={**COMMON_ERRORS, **_CONFLICT},
)
def stop_canary(project_id: UUID, canary_id: UUID, auth: Auth, db: Db, now: Now) -> CanaryDetail:
    project, role = authorize_project(db, auth, project_id, Permission.POLICIES_PUBLISH)
    canary, policy = _find(db, project, canary_id)
    try:
        canaries.stop(
            db,
            project=project,
            policy=policy,
            canary_id=canary_id,
            actor=audit.actor_for_user(auth.user.id),
            now=now,
        )
    except canaries.CanaryError as exc:
        db.rollback()
        raise _refused(exc) from exc
    db.commit()
    return _detail(db, canary, policy, role, now)
