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


@router.get(
    "/models",
    response_model=ModelList,
    summary="List the model aliases this key may use",
    responses={401: {"model": ErrorResponse, "description": "Missing or invalid API key"}},
)
async def list_models(
    request: Request, auth: Annotated[AuthContext, Depends(authenticate)]
) -> ModelList:
    catalog: Catalog = request.app.state.catalog
    routed = _capabilities(catalog.default.capabilities)

    classes = sorted(allowed_task_classes(auth.task_classes) - {DEFAULT_TASK_CLASS})
    entries = [ModelEntry(id=f"{TENAX_PREFIX}auto", capabilities=routed)]
    entries.append(ModelEntry(id=f"{TENAX_PREFIX}{DEFAULT_TASK_CLASS}", capabilities=routed))
    entries.extend(ModelEntry(id=f"{TENAX_PREFIX}{name}", capabilities=routed) for name in classes)
    entries.extend(
        ModelEntry(id=deployment.alias, capabilities=_capabilities(deployment.capabilities))
        for deployment in catalog.deployments
    )
    return ModelList(data=entries)
