"""Live shadow over HTTP: see, approve and end a project's approval (ADR 0047).

Approving needs ``shadow.run_live`` and both confirmations: the calls are billed, and they
send copies of application requests to another model. What the calls showed is in Insights
(``GET /projects/{project_id}/insights/live-shadow``).
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app import audit, live_shadow
from app.api.v1.common import StrictModel
from app.connect import money
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse
from app.identity.deps import Auth, Db, Now, authorize_project
from app.identity.rbac import Permission, Role, can
from app.insights.common import policy_ref, policy_versions, utc
from app.insights.schemas import PolicyRef
from app.models import Project
from app.policies import find_live_shadow

router = APIRouter(prefix="/api/v1", tags=["live shadow"])

_CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "The project has no shadow policy"}
}


class LiveShadowApprove(StrictModel):
    sample_percent: Annotated[int, Field(ge=1, le=live_shadow.MAX_SAMPLE_PERCENT)]
    daily_limit_usd: Decimal = Field(
        gt=0,
        le=live_shadow.MAX_DAILY_LIMIT_USD,
        max_digits=18,
        decimal_places=8,
        description="What these calls may cost per UTC day. A call is made only when its "
        "upper bound still fits. They also count against the project's budgets",
    )
    expires_in_days: Annotated[int, Field(ge=1, le=live_shadow.MAX_DAYS)]
    confirm_billable: bool = Field(
        default=False, description="Must be true: each call is billed by the provider"
    )
    confirm_content_sharing: bool = Field(
        default=False,
        description="Must be true: each call sends a copy of an application's request to the "
        "model the shadow policy chooses",
    )


class LiveShadowApproval(BaseModel):
    policy: PolicyRef
    sample_percent: int
    daily_limit_usd: str
    approved_by: str
    approved_at: datetime
    expires_at: datetime
    expired: bool


class LiveShadowState(BaseModel):
    shadow_policy: PolicyRef | None = Field(description="The version an approval would be for")
    approval: LiveShadowApproval | None
    # This UTC day, counted when a call is made. Spend is null without spend.read.
    calls_today: int
    spent_today_usd: str | None


def _state(db: Db, project: Project, role: Role, now: datetime) -> LiveShadowState:
    config = find_live_shadow(db, project)
    shadow_id = project.shadow_policy_version_id
    names = policy_versions(
        db, project.org_id, [shadow_id, None if config is None else config.policy_version_id]
    )
    approval: LiveShadowApproval | None = None
    if config is not None:
        policy = policy_ref(names, config.policy_version_id)
        if policy is not None:
            approval = LiveShadowApproval(
                policy=policy,
                sample_percent=config.sample_percent,
                daily_limit_usd=money(config.daily_limit_usd),
                approved_by=config.approved_by,
                approved_at=utc(config.approved_at),
                expires_at=utc(config.expires_at),
                expired=utc(config.expires_at) <= now,
            )
    day = live_shadow.today(db, project, now)
    spent = Decimal(0) if day is None else day.spent_usd
    return LiveShadowState(
        shadow_policy=policy_ref(names, shadow_id),
        approval=approval,
        calls_today=0 if day is None else day.calls,
        spent_today_usd=money(spent) if can(role, Permission.SPEND_READ) else None,
    )


@router.get(
    "/projects/{project_id}/live-shadow",
    response_model=LiveShadowState,
    summary="Whether the shadow policy's choices are also called, and today's use",
    responses=COMMON_ERRORS,
)
def get_live_shadow(project_id: UUID, auth: Auth, db: Db, now: Now) -> LiveShadowState:
    project, role = authorize_project(db, auth, project_id, Permission.POLICIES_READ)
    return _state(db, project, role, now)


@router.put(
    "/projects/{project_id}/live-shadow",
    response_model=LiveShadowState,
    summary="Approve extra calls for the current shadow version",
    description="For a sample of routed requests whose routes differ, the gateway also calls "
    "what the shadow policy chose, after the served answer is ready. The served answer never "
    "changes. Only deployments the served policy itself would accept, on hosts the operator "
    "listed in `LIVE_SHADOW_ALLOWED_HOSTS`, are called. Replaces an earlier approval; ends "
    "when the shadow policy changes.",
    responses={**COMMON_ERRORS, **_CONFLICT},
)
def approve_live_shadow(
    project_id: UUID, body: LiveShadowApprove, auth: Auth, db: Db, now: Now
) -> LiveShadowState:
    project, role = authorize_project(db, auth, project_id, Permission.SHADOW_RUN_LIVE)
    for field, given in (
        ("confirm_billable", body.confirm_billable),
        ("confirm_content_sharing", body.confirm_content_sharing),
    ):
        if not given:
            raise ApiError(ErrorCode.INVALID_REQUEST, f"Invalid request. {field}: must be true")
    try:
        live_shadow.approve(
            db,
            project=project,
            sample_percent=body.sample_percent,
            daily_limit_usd=body.daily_limit_usd,
            days=body.expires_in_days,
            actor=audit.actor_for_user(auth.user.id),
            now=now,
        )
    except live_shadow.NoShadowPolicy as exc:
        db.rollback()
        raise ApiError(
            ErrorCode.CONFLICT, "Choose a shadow policy for this project first."
        ) from exc
    db.commit()
    return _state(db, project, role, now)


@router.delete(
    "/projects/{project_id}/live-shadow",
    response_model=LiveShadowState,
    summary="End the approval: the shadow policy is only observed again",
    responses=COMMON_ERRORS,
)
def end_live_shadow(project_id: UUID, auth: Auth, db: Db, now: Now) -> LiveShadowState:
    project, role = authorize_project(db, auth, project_id, Permission.SHADOW_RUN_LIVE)
    live_shadow.end(db, project=project, actor=audit.actor_for_user(auth.user.id))
    db.commit()
    return _state(db, project, role, now)
