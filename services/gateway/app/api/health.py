"""Liveness and readiness (SPEC.md sections 5.1 and 16.4).

Responses name checks but never expose URLs, credentials or configuration.
"""

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from app.dev_upstream import DevUpstream

router = APIRouter(prefix="/health", tags=["health"])

SERVICE_NAME = "gateway"


class LiveResponse(BaseModel):
    service: Literal["gateway"]
    status: Literal["ok"]


class ReadyResponse(BaseModel):
    service: Literal["gateway"]
    status: Literal["ok", "unavailable"]
    checks: dict[str, Literal["ok", "failed"]]


@router.get("/live", response_model=LiveResponse, summary="Process is running")
async def live() -> LiveResponse:
    return LiveResponse(service=SERVICE_NAME, status="ok")


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse, "description": "A dependency is unavailable"}},
    summary="Gateway can serve requests",
)
async def ready(request: Request, response: Response) -> ReadyResponse:
    """Phase 0: ready means the development upstream answers its own readiness probe.

    Phase 1 replaces this with the dependencies the real hot path needs.
    """
    checks: dict[str, Literal["ok", "failed"]] = {}
    dev_upstream: DevUpstream | None = getattr(request.app.state, "dev_upstream", None)
    if dev_upstream is not None:
        checks["dev_upstream"] = "ok" if await dev_upstream.is_ready() else "failed"

    healthy = all(value == "ok" for value in checks.values())
    if not healthy:
        response.status_code = 503
    return ReadyResponse(
        service=SERVICE_NAME, status="ok" if healthy else "unavailable", checks=checks
    )
