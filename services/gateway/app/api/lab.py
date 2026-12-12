"""Tenax Lab's internal endpoints (ADR 0030): for the control plane, never for applications.

- ``POST /internal/v1/lab/snapshot``: a project's routing state as a stored-snapshot
  document, plus which of its deployments a live Lab call may reach.
- ``POST /internal/v1/lab/execute``: one live call along the aliases a stored decision
  chose (see ``app.lab.execute``).

Both exist only when ``INTERNAL_API_TOKEN`` is set, require it, and are left out of
the public OpenAPI document, like ``/internal/v1/probe``. The organization in a body is
checked against the project: a project of another organization is "not found".
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from adaptive_router import parse_policy
from adaptive_router.policies import NAME_PATTERN
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from tenax_security.egress import parse_allowed_hosts

from app.api.internal import InternalOnly
from app.lab.capture import live_allowed, snapshot_document
from app.lab.execute import LabCall, LabExecutor
from app.providers.base import ChatRequest, Message
from app.request_id import get_request_id
from app.routing.service import RoutingService

router = APIRouter(prefix="/internal/v1/lab", include_in_schema=False)

TaskClass = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]
Alias = Annotated[str, Field(pattern=NAME_PATTERN)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SnapshotRequest(_Strict):
    org_id: UUID
    project_id: UUID
    task_classes: list[TaskClass] = Field(min_length=1, max_length=32)


class SnapshotResponse(BaseModel):
    found: bool
    # adaptive_router.snapshots.RoutingSnapshotDocument, as JSON
    snapshot: dict[str, Any] | None = None
    live_allowed_deployment_ids: list[UUID] = Field(default_factory=list)


class LabMessage(_Strict):
    role: Literal["system", "developer", "user", "assistant"]
    content: str = Field(max_length=65_536)


class LabTarget(_Strict):
    alias: Alias
    deployment_id: UUID


class ExecuteRequest(_Strict):
    org_id: UUID
    project_id: UUID
    purpose: Literal["benchmark", "evaluation", "playground"]
    task_class: TaskClass
    policy: dict[str, Any]
    policy_version_id: UUID | None = None
    targets: list[LabTarget] = Field(min_length=1, max_length=10)
    messages: list[LabMessage] = Field(min_length=1, max_length=50)
    max_tokens: int | None = Field(default=None, ge=1, le=32_768)
    temperature: float | None = Field(default=None, ge=0, le=2)
    stream: bool = False


class ExecuteResponse(BaseModel):
    status: Literal["succeeded", "failed", "refused"]
    code: str | None = None
    reasons: dict[str, list[str]] = Field(default_factory=dict)
    # The req_... id the call is recorded under (its trace in Insights).
    request_id: str | None = None
    served_alias: str | None = None
    served_deployment_id: UUID | None = None
    attempts: int = 0
    cost_usd: Decimal | None = None
    cost_uncertain: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_source: str | None = None
    ttfb_ms: int | None = None
    duration_ms: int = 0
    content: str | None = None


@router.post("/snapshot", response_model=SnapshotResponse)
async def lab_snapshot(
    body: SnapshotRequest, request: Request, _: InternalOnly
) -> SnapshotResponse:
    routing: RoutingService = request.app.state.routing
    state = await routing.lab_state(body.org_id, body.project_id, body.task_classes)
    if state is None:
        return SnapshotResponse(found=False)
    open_aliases = await routing.open_aliases(state.catalog)
    document = snapshot_document(state, open_aliases=open_aliases, captured_at=datetime.now(UTC))
    settings = request.app.state.settings
    hosts = parse_allowed_hosts(settings.lab_live_allowed_hosts) & parse_allowed_hosts(
        settings.upstream_allowed_hosts
    )
    return SnapshotResponse(
        found=True,
        snapshot=document.model_dump(mode="json"),
        live_allowed_deployment_ids=live_allowed(state, hosts),
    )


@router.post("/execute", response_model=ExecuteResponse)
async def lab_execute(body: ExecuteRequest, request: Request, _: InternalOnly) -> ExecuteResponse:
    document, _report = parse_policy(body.policy)
    if document is None:
        return ExecuteResponse(status="refused", code="POLICY_INVALID")
    executor: LabExecutor = request.app.state.lab_executor
    outcome = await executor.run(
        LabCall(
            org_id=body.org_id,
            project_id=body.project_id,
            purpose=body.purpose,
            task_class=body.task_class,
            document=document,
            policy_version_id=body.policy_version_id,
            targets=tuple((target.alias, target.deployment_id) for target in body.targets),
            chat=ChatRequest(
                messages=tuple(Message(m.role, m.content) for m in body.messages),
                max_tokens=body.max_tokens,
                temperature=body.temperature,
                stream=body.stream,
                include_usage=body.stream,
            ),
            request_id=get_request_id(request),
        )
    )
    return ExecuteResponse(
        status=outcome.status,
        code=outcome.code,
        reasons=outcome.reasons,
        request_id=outcome.request_id,
        served_alias=outcome.served_alias,
        served_deployment_id=outcome.served_deployment_id,
        attempts=outcome.attempts,
        cost_usd=outcome.cost_usd,
        cost_uncertain=outcome.cost_uncertain,
        input_tokens=outcome.input_tokens,
        output_tokens=outcome.output_tokens,
        usage_source=outcome.usage_source,
        ttfb_ms=outcome.ttfb_ms,
        duration_ms=outcome.duration_ms,
        content=outcome.content,
    )
