"""POST /v1/chat/completions: the gateway hot path (SPEC.md sections 5.2 to 5.6).

authenticate -> validate -> resolve the alias -> check capabilities -> call the
provider -> return JSON, or relay SSE. There is one attempt and no routing yet:
``tenax/auto`` and ``tenax/<task-class>`` resolve to the catalog's default
deployment, and AdaptiveRouter (Phase 2) will choose among eligible ones.
"""

import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.responses import Response

from app.auth.dependency import AuthContext, authenticate
from app.catalog import Catalog
from app.errors import ErrorCode, ErrorResponse, GatewayError
from app.execution import dispatcher, stream
from app.providers.base import (
    ChatRequest,
    Message,
    ProviderAdapter,
    ProviderError,
    UnsupportedFeatureError,
    UsageSource,
)
from app.request_id import get_request_id
from app.request_validation.aliases import TASK_CLASS_HEADER, ResolvedModel, resolve_model
from app.settings import Settings
from app.wire import ChatCompletionRequest, ChatCompletionResponse

logger = logging.getLogger("tenax.gateway.access")

router = APIRouter(prefix="/v1", tags=["chat"])

# Accepted by the full gateway; validated against project policies, which do
# not exist until Phase 2. Rejected rather than ignored.
_UNSUPPORTED_HEADERS = ("x-tenax-policy",)

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _to_chat_request(body: ChatCompletionRequest) -> ChatRequest:
    return ChatRequest(
        messages=tuple(Message(role=m.role, content=m.content) for m in body.messages),
        max_tokens=body.max_tokens,
        temperature=body.temperature,
        top_p=body.top_p,
        stream=body.stream,
        include_usage=bool(body.stream_options and body.stream_options.include_usage),
    )


def _log(
    *,
    request_id: str,
    auth: AuthContext,
    resolved: ResolvedModel,
    streamed: bool,
    started: float,
    outcome: str,
    detail: str | None = None,
    chunks: int | None = None,
    usage: str | None = None,
) -> None:
    """One metadata-only line per request. Never content, never credentials."""
    logger.info(
        "request_id=%s project_id=%s key=%s alias=%s kind=%s task_class=%s deployment=%s "
        "stream=%s outcome=%s duration_ms=%d%s%s%s",
        request_id,
        auth.project_id,
        auth.key_prefix,
        resolved.requested,
        resolved.kind,
        resolved.task_class,
        resolved.deployment.alias,
        str(streamed).lower(),
        outcome,
        round((time.monotonic() - started) * 1000),
        f" chunks={chunks}" if chunks is not None else "",
        f" usage={usage}" if usage is not None else "",
        f" detail={detail!r}" if detail else "",
    )


@router.post(
    "/chat/completions",
    response_model=ChatCompletionResponse,
    response_model_exclude_unset=True,
    summary="Create a chat completion",
    responses={
        200: {
            "description": "A chat completion, or with `stream: true` a `text/event-stream` "
            "of `chat.completion.chunk` events ending in `data: [DONE]`. A stream that "
            'fails after it began ends with a `data: {"error": ...}` event (code '
            "`STREAM_INTERRUPTED`) and no `[DONE]`.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        400: {"model": ErrorResponse, "description": "Invalid or unsupported request"},
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        403: {"model": ErrorResponse, "description": "The key may not call inference"},
        404: {"model": ErrorResponse, "description": "Unknown model alias"},
        413: {"model": ErrorResponse, "description": "Request body too large"},
        502: {"model": ErrorResponse, "description": "The upstream rejected the request"},
        503: {"model": ErrorResponse, "description": "The upstream is unavailable"},
        504: {"model": ErrorResponse, "description": "The upstream timed out"},
    },
)
async def create_chat_completion(
    request: Request,
    body: ChatCompletionRequest,
    auth: Annotated[AuthContext, Depends(authenticate)],
) -> Response:
    """Send a chat request to the model chosen for `model`.

    `model` is `tenax/auto`, `tenax/<task-class>` or an alias from `GET /v1/models`.
    Parameters outside the documented subset are rejected, not ignored.
    """
    started = time.monotonic()
    request_id = get_request_id(request)
    settings: Settings = request.app.state.settings
    catalog: Catalog = request.app.state.catalog

    for header in _UNSUPPORTED_HEADERS:
        if header in request.headers:
            raise GatewayError(
                ErrorCode.UNSUPPORTED_FEATURE,
                f"The {header} header is not supported in this build.",
            )
    if body.stream_options is not None and not body.stream:
        raise GatewayError(
            ErrorCode.INVALID_REQUEST, "stream_options is only allowed when stream is true."
        )

    resolved = resolve_model(
        body.model,
        header_task_class=request.headers.get(TASK_CLASS_HEADER),
        project_task_classes=auth.task_classes,
        catalog=catalog,
    )
    deployment = resolved.deployment
    adapter: ProviderAdapter = request.app.state.providers[deployment.provider_type]

    chat = _to_chat_request(body)
    try:
        adapter.validate_capabilities(chat, deployment)
    except UnsupportedFeatureError as exc:
        raise GatewayError(
            ErrorCode.UNSUPPORTED_FEATURE,
            f"The model alias {resolved.requested!r} does not support {exc.feature}.",
        ) from exc
    prepared = adapter.prepare_request(chat, deployment)

    if not chat.stream:
        try:
            result = await dispatcher.complete(
                adapter, deployment, prepared, deadline_seconds=settings.request_deadline_seconds
            )
        except ProviderError as exc:
            _log(
                request_id=request_id,
                auth=auth,
                resolved=resolved,
                streamed=False,
                started=started,
                outcome=str(exc.kind),
                detail=exc.detail,
            )
            raise dispatcher.to_gateway_error(exc) from exc
        _log(
            request_id=request_id,
            auth=auth,
            resolved=resolved,
            streamed=False,
            started=started,
            outcome="ok",
            usage=result.usage.source.value,
        )
        return JSONResponse(result.payload)

    try:
        first, events = await stream.open_stream(adapter, deployment, prepared)
    except ProviderError as exc:
        _log(
            request_id=request_id,
            auth=auth,
            resolved=resolved,
            streamed=True,
            started=started,
            outcome=str(exc.kind),
            detail=exc.detail,
        )
        raise dispatcher.to_gateway_error(exc) from exc

    def finish(outcome: stream.StreamOutcome) -> None:
        if outcome.completed:
            label = "ok"
        elif outcome.client_disconnected:
            label = "client_disconnected"
        else:
            label = "interrupted"
        usage = outcome.usage.source if outcome.usage else UsageSource.UNAVAILABLE
        _log(
            request_id=request_id,
            auth=auth,
            resolved=resolved,
            streamed=True,
            started=started,
            outcome=label,
            detail=outcome.failure,
            chunks=outcome.chunks,
            usage=usage.value,
        )

    body_iterator = stream.relay(
        first,
        events,
        request_id=request_id,
        include_usage=chat.include_usage,
        max_seconds=settings.stream_max_seconds,
        outcome=stream.StreamOutcome(),
        on_finish=finish,
    )
    return StreamingResponse(body_iterator, media_type="text/event-stream", headers=_SSE_HEADERS)
