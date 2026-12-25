"""Tenax Insights: traffic, spend, latency and observe-mode views (SPEC.md section 19).

Read-only views over the gateway's ledger (requests, attempts, usage and cost) and
the router's decision records. The organization comes from the path and is checked
against the caller's membership; an optional ``project_id`` narrows the view to one
of its projects. Windows are UTC, at most 31 days, and place a request by when it
started. Every figure is read from a persisted record at request time: nothing is
sampled, cached or invented, and empty windows return zeros and empty lists.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset
from app.errors import COMMON_ERRORS
from app.identity.deps import Auth, Db, Now, authorize_project
from app.identity.rbac import Permission
from app.insights import aggregates, calibration, live_shadow, observe
from app.insights.common import Scope, Window, authorize_scope
from app.insights.schemas import (
    CalibrationReport,
    LatencyReport,
    LiveShadowReport,
    ObserveModeReport,
    OverviewOut,
    UsageGrouping,
    UsageReport,
)

router = APIRouter(prefix="/api/v1", tags=["insights"])

Since = Annotated[
    datetime | None,
    Query(description="Start of the window, inclusive (UTC). Default: 24 hours before `until`."),
]
Until = Annotated[
    datetime | None, Query(description="End of the window, exclusive (UTC). Default: now.")
]
ProjectFilter = Annotated[
    UUID | None, Query(description="Only this project, which must belong to the organization.")
]


@router.get(
    "/organizations/{org_id}/insights/overview",
    response_model=OverviewOut,
    summary="Requests, attempts, latency, spend and alerts for a window",
    responses=COMMON_ERRORS,
)
def get_overview(
    org_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    since: Since = None,
    until: Until = None,
    project_id: ProjectFilter = None,
) -> OverviewOut:
    """Spend and tokens are null without `spend.read`; budget alerts need `budgets.read`."""
    scope = authorize_scope(db, auth, org_id, project_id, Permission.INSIGHTS_READ)
    return aggregates.overview(db, scope, Window.parse(since, until, now), now)


@router.get(
    "/organizations/{org_id}/insights/usage",
    response_model=UsageReport,
    summary="Cost and tokens, by project, model, provider, task class, key or day",
    responses=COMMON_ERRORS,
)
def get_usage(
    org_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    group_by: Annotated[UsageGrouping, Query()] = "project",
    since: Since = None,
    until: Until = None,
    project_id: ProjectFilter = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> UsageReport:
    """Grouping by `key` also needs `keys.read`."""
    scope = authorize_scope(db, auth, org_id, project_id, Permission.SPEND_READ)
    window = Window.parse(since, until, now)
    return aggregates.usage(db, scope, window, group_by, limit, offset)


@router.get(
    "/organizations/{org_id}/insights/latency",
    response_model=LatencyReport,
    summary="Latency, outcomes and fallbacks over time, and per deployment",
    responses=COMMON_ERRORS,
)
def get_latency(
    org_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    bucket: Annotated[
        Literal["hour", "day"] | None,
        Query(description="Default: hourly up to 48 hours, else daily. Hourly needs <= 7 days."),
    ] = None,
    since: Since = None,
    until: Until = None,
    project_id: ProjectFilter = None,
) -> LatencyReport:
    scope = authorize_scope(db, auth, org_id, project_id, Permission.INSIGHTS_READ)
    window = Window.parse(since, until, now)
    chosen = window.check_bucket(bucket or window.default_bucket())
    return aggregates.latency(db, scope, window, chosen)


@router.get(
    "/projects/{project_id}/insights/observe-mode",
    response_model=ObserveModeReport,
    summary="What the shadow policy would have chosen, next to what was served",
    responses=COMMON_ERRORS,
)
def get_observe_mode(
    project_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    since: Since = None,
    until: Until = None,
) -> ObserveModeReport:
    """The window places a shadow decision by when it was recorded. The estimated
    difference is null without `spend.read`."""
    project, role = authorize_project(db, auth, project_id, Permission.INSIGHTS_READ)
    scope = Scope(org_id=project.org_id, project_id=project.id, role=role)
    return observe.observe_mode(db, scope, Window.parse(since, until, now), project)


@router.get(
    "/projects/{project_id}/insights/live-shadow",
    response_model=LiveShadowReport,
    summary="Served and shadow routes of the same requests, both measured",
    responses=COMMON_ERRORS,
)
def get_live_shadow_report(
    project_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    since: Since = None,
    until: Until = None,
    shadow_version_id: Annotated[
        UUID | None,
        Query(description="A shadow policy version. Default: the project's current one."),
    ] = None,
) -> LiveShadowReport:
    """The window places a pair by when its shadow call ended. Cost is null without
    `spend.read`."""
    project, role = authorize_project(db, auth, project_id, Permission.INSIGHTS_READ)
    scope = Scope(org_id=project.org_id, project_id=project.id, role=role)
    window = Window.parse(since, until, now)
    return live_shadow.report(db, scope, window, project, shadow_version_id)


@router.get(
    "/projects/{project_id}/insights/calibration",
    response_model=CalibrationReport,
    summary="Routing's estimates against what then happened",
    responses=COMMON_ERRORS,
)
def get_calibration(
    project_id: UUID, auth: Auth, db: Db, now: Now, since: Since = None, until: Until = None
) -> CalibrationReport:
    """Reliability, latency and cost as each decision predicted them for the deployment it
    chose, and as that deployment's first attempt measured them. Cost is null without
    `spend.read`."""
    project, role = authorize_project(db, auth, project_id, Permission.INSIGHTS_READ)
    scope = Scope(org_id=project.org_id, project_id=project.id, role=role)
    window = Window.parse(since, until, now)
    return calibration.report(db, scope, window, project)
