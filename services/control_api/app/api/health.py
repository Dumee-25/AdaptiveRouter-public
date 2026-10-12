"""Liveness and readiness. Responses name checks, never URLs or credentials."""

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import Engine

from app.schema_state import CheckState, readiness_checks

router = APIRouter(prefix="/health", tags=["health"])

SERVICE_NAME = "control-api"


class LiveResponse(BaseModel):
    service: Literal["control-api"]
    status: Literal["ok"]


class ReadyResponse(BaseModel):
    service: Literal["control-api"]
    status: Literal["ok", "unavailable"]
    checks: dict[str, CheckState]


@router.get("/live", response_model=LiveResponse, summary="Process is running")
def live() -> LiveResponse:
    return LiveResponse(service=SERVICE_NAME, status="ok")


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse, "description": "Database down or not migrated"}},
    summary="Database is reachable and migrated to head",
)
def ready(request: Request, response: Response) -> ReadyResponse:
    # A plain `def`: the database call blocks, so FastAPI runs it in its threadpool.
    engine: Engine = request.app.state.engine
    checks = readiness_checks(engine)
    healthy = all(value == "ok" for value in checks.values())
    if not healthy:
        response.status_code = 503
    return ReadyResponse(
        service=SERVICE_NAME, status="ok" if healthy else "unavailable", checks=checks
    )
