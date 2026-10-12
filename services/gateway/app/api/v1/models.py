"""GET /v1/models: the aliases this key may use (SPEC.md section 5.1)."""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from app.auth.dependency import AuthContext, authenticate
from app.catalog import Catalog
from app.errors import ErrorResponse
from app.providers.base import Capabilities
from app.request_validation.aliases import DEFAULT_TASK_CLASS, TENAX_PREFIX, allowed_task_classes
from app.routing.service import RoutingService

router = APIRouter(prefix="/v1", tags=["models"])


class ModelCapabilities(BaseModel):
    chat: bool
    streaming: bool
    stream_usage: bool
    system_messages: bool
    developer_role: bool


class ModelEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    object: str = "model"
    # Not meaningful for an alias; present because OpenAI clients require it.
    created: int = 0
    owned_by: str = "tenax"
    capabilities: ModelCapabilities


class ModelList(BaseModel):
    object: str = "list"
    data: list[ModelEntry]


def _capabilities(value: Capabilities) -> ModelCapabilities:
    return ModelCapabilities(**asdict(value))


def _routed_capabilities(catalog: Catalog) -> ModelCapabilities:
    """What ``tenax/auto`` and ``tenax/<task-class>`` may be able to do.

    The router picks per request among the deployments it can price and time, so
    the honest answer is "whatever some such deployment supports". A request that
    needs more than any one deployment offers is refused with
    ``NO_ELIGIBLE_DEPLOYMENT`` rather than half-served.
    """
    routable = []
    for deployment in catalog.deployments:
        candidate = catalog.candidates.get(deployment.alias)
        if (
            candidate is not None
            and candidate.enabled
            and candidate.rate_card is not None
            and candidate.latency is not None
        ):
            routable.append(deployment.capabilities)
    pool = routable or [d.capabilities for d in catalog.deployments]
    return ModelCapabilities(
        chat=any(c.chat for c in pool),
        streaming=any(c.streaming for c in pool),
        stream_usage=any(c.stream_usage for c in pool),
        system_messages=any(c.system_messages for c in pool),
        developer_role=any(c.developer_role for c in pool),
    )


@router.get(
    "/models",
    response_model=ModelList,
    summary="List the model aliases this key may use",
    responses={401: {"model": ErrorResponse, "description": "Missing or invalid API key"}},
)
async def list_models(
    request: Request, auth: Annotated[AuthContext, Depends(authenticate)]
) -> ModelList:
    routing: RoutingService = request.app.state.routing
    catalog = await routing.catalog(auth.project_id)
    routed = _routed_capabilities(catalog)

    classes = sorted(allowed_task_classes(auth.task_classes) - {DEFAULT_TASK_CLASS})
    entries = [ModelEntry(id=f"{TENAX_PREFIX}auto", capabilities=routed)]
    entries.append(ModelEntry(id=f"{TENAX_PREFIX}{DEFAULT_TASK_CLASS}", capabilities=routed))
    entries.extend(ModelEntry(id=f"{TENAX_PREFIX}{name}", capabilities=routed) for name in classes)
    entries.extend(
        ModelEntry(id=deployment.alias, capabilities=_capabilities(deployment.capabilities))
        for deployment in catalog.deployments
    )
    return ModelList(data=entries)
