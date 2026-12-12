"""GET /metrics: Prometheus exposition, on the internal listener only (ADR 0033).

Not part of the public contract (left out of the OpenAPI document). The listener
middleware refuses it on the public port, and refuses it everywhere when there is
no internal port, because it has no authentication of its own: the network is its
boundary (SPEC.md section 16.4).
"""

from fastapi import APIRouter, Request
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.responses import Response

from app.metrics import GatewayMetrics

router = APIRouter(include_in_schema=False)


@router.get("/metrics")
async def metrics(request: Request) -> Response:
    registry: GatewayMetrics = request.app.state.metrics
    return Response(generate_latest(registry.registry), media_type=CONTENT_TYPE_LATEST)
