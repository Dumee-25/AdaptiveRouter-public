"""The Decision Explorer: request history and per-request traces (SPEC.md 19, 13.3).

Metadata only. No prompt or response content is stored anywhere, so none is returned.
A request is addressed by the gateway's ``req_...`` id; its organization comes from
the record, and a request of an organization the caller does not belong to is
``404``, the same as one that does not exist.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Path, Query

from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset
from app.api.v1.insights import ProjectFilter, Since, Until
from app.errors import COMMON_ERRORS
from app.identity.deps import Auth, Db, Now
from app.identity.rbac import Permission
from app.insights import traces
from app.insights.common import Window, authorize_scope
from app.insights.schemas import (
    AttemptList,
    DecisionView,
    RequestList,
    RequestOrigin,
    RequestStatus,
    RequestTrace,
    SortField,
    SortOrder,
)
from app.insights.traces import REQUEST_ID_PATTERN, RequestFilters

router = APIRouter(prefix="/api/v1", tags=["requests"])

# Codes, aliases, providers, task classes and policy names share this shape.
_NAME_LIKE = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$"

RequestIdPath = Annotated[
    str, Path(pattern=REQUEST_ID_PATTERN, description="The gateway's req_... id")
]


def _token(description: str, max_length: int = 100) -> Any:
    return Query(max_length=max_length, pattern=_NAME_LIKE, description=description)


@router.get(
    "/organizations/{org_id}/requests",
    response_model=RequestList,
    summary="Requests in a window, filtered and sorted",
    responses=COMMON_ERRORS,
)
def list_requests(
    org_id: UUID,
    auth: Auth,
    db: Db,
    now: Now,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
    since: Since = None,
    until: Until = None,
    project_id: ProjectFilter = None,
    key_id: Annotated[UUID | None, Query(description="Needs keys.read")] = None,
    status: Annotated[RequestStatus | None, Query()] = None,
    error: Annotated[
        str | None, _token("The request's error code or any attempt's error type", 40)
    ] = None,
    task_class: Annotated[str | None, _token("Task class", 32)] = None,
    provider: Annotated[str | None, _token("A provider any call went to", 32)] = None,
    alias: Annotated[str | None, _token("The alias that served the request", 63)] = None,
    policy: Annotated[str | None, _token("Routing policy name (any version)", 63)] = None,
    request_id: Annotated[
        str | None, Query(pattern=REQUEST_ID_PATTERN, description="One req_... id")
    ] = None,
    has_fallback: Annotated[
        bool | None, Query(description="Only requests that did, or did not, fall back")
    ] = None,
    origin: Annotated[
        RequestOrigin | None, Query(description="api (applications), lab (Tenax Lab) or shadow")
    ] = None,
    sort: Annotated[SortField, Query(description="cost_usd needs spend.read")] = "started_at",
    order: Annotated[SortOrder, Query()] = "desc",
) -> RequestList:
    scope = authorize_scope(db, auth, org_id, project_id, Permission.TRACES_READ)
    filters = RequestFilters(
        project_id=project_id,
        key_id=key_id,
        status=status,
        error=error,
        task_class=task_class,
        provider=provider,
        alias=alias,
        policy=policy,
        request_id=request_id,
        has_fallback=has_fallback,
        origin=origin,
    )
    return traces.list_requests(
        db,
        scope,
        Window.parse(since, until, now),
        filters,
        sort=sort,
        order=order,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/requests/{request_id}",
    response_model=RequestTrace,
    summary="One request's trace: attempts, usage, cost, reservations and decision",
    responses=COMMON_ERRORS,
)
def get_request(request_id: RequestIdPath, auth: Auth, db: Db) -> RequestTrace:
    row, scope = traces.find_request(db, auth, request_id)
    return traces.trace(db, row, scope)


@router.get(
    "/requests/{request_id}/attempts",
    response_model=AttemptList,
    summary="One request's attempts, in order, with usage and cost",
    responses=COMMON_ERRORS,
)
def get_request_attempts(request_id: RequestIdPath, auth: Auth, db: Db) -> AttemptList:
    row, scope = traces.find_request(db, auth, request_id)
    return AttemptList(request_id=row.request_id, data=traces.attempts_of(db, row, scope))


@router.get(
    "/requests/{request_id}/decision",
    response_model=DecisionView,
    summary="The routing decision and, in observe mode, the shadow decision",
    responses=COMMON_ERRORS,
)
def get_request_decision(request_id: RequestIdPath, auth: Auth, db: Db) -> DecisionView:
    row, _scope = traces.find_request(db, auth, request_id)
    return traces.decision_view(db, row)
