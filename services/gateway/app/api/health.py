"""Liveness and readiness (SPEC.md sections 5.1 and 16.4).

Responses name checks but never expose URLs, credentials or configuration.

Readiness is about the gateway's own dependencies (its database and the Redis
that holds rate limits, concurrency and circuit state), not provider health. A
provider outage is handled per request and by circuit breakers; taking the whole
gateway out of rotation for it would make an outage worse.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from app.auth.store import KeyStore
from app.coordination.state import Coordinator
from app.routing.store import RoutingStore

router = APIRouter(prefix="/health", tags=["health"])

SERVICE_NAME = "gateway"
READY_TIMEOUT_SECONDS = 2.0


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
    summary="The gateway can authenticate and serve requests",
)
async def ready(request: Request, response: Response) -> ReadyResponse:
    keys: KeyStore = request.app.state.key_store
    routing: RoutingStore = request.app.state.routing_store
    coordinator: Coordinator = request.app.state.coordinator

    async def probe(ping: Callable[[], Awaitable[bool]]) -> bool:
        try:
            async with asyncio.timeout(READY_TIMEOUT_SECONDS):
                return await ping()
        except Exception:
            return False

    # Keys and routing state live in the same database but are separate checks:
    # a database that is up but not migrated to this code's schema fails the second.
    database_ok = await probe(keys.ping)
    routing_ok = await probe(routing.ping)
    # Without Redis every governed request is refused (fail closed), so the
    # instance is not ready to serve.
    coordination_ok = await probe(coordinator.ping)

    checks: dict[str, Literal["ok", "failed"]] = {
        "database": "ok" if database_ok else "failed",
        "routing": "ok" if routing_ok else "failed",
        "coordination": "ok" if coordination_ok else "failed",
    }
    ready = database_ok and routing_ok and coordination_ok
    if not ready:
        response.status_code = 503
    return ReadyResponse(
        service=SERVICE_NAME, status="ok" if ready else "unavailable", checks=checks
    )
