"""POST /v1/chat/completions: DEVELOPMENT-ONLY pass-through (Phase 0).

There is no authentication, routing, fallback or streaming here. The endpoint
validates the request against the documented subset and forwards it to the one
configured development upstream. Phase 1 replaces it (see
``app/dev_upstream.py``). The router is only mounted when ``APP_ENV`` is
"development".
"""

from fastapi import APIRouter, Request

from app.api.v1.schemas import ChatCompletionRequest, ChatCompletionResponse
from app.dev_upstream import DevUpstream
from app.errors import ErrorCode, ErrorResponse, GatewayError

router = APIRouter(prefix="/v1", tags=["chat (development only)"])

# The only model alias available before Phase 1 adds alias resolution (SPEC.md 5.4).
SUPPORTED_MODEL = "tenax/auto"

# Accepted by the full gateway, validated against project configuration. There is
# no project configuration yet, so they are rejected rather than ignored.
_UNSUPPORTED_HEADERS = ("x-tenax-task-class", "x-tenax-policy")


@router.post(
    "/chat/completions",
    response_model=ChatCompletionResponse,
    response_model_exclude_unset=True,
    summary="Create a chat completion (development-only pass-through)",
    responses={
        400: {"model": ErrorResponse, "description": "Invalid or unsupported request"},
        404: {"model": ErrorResponse, "description": "Unknown model alias"},
        502: {"model": ErrorResponse, "description": "The upstream rejected or returned garbage"},
        503: {"model": ErrorResponse, "description": "The upstream is unavailable"},
        504: {"model": ErrorResponse, "description": "The upstream timed out"},
    },
)
async def create_chat_completion(
    request: Request, body: ChatCompletionRequest
) -> ChatCompletionResponse:
    """Forward a non-streaming chat completion to the development upstream.

    **Development only.** No authentication, routing, streaming or metering.
    The `model` must be `tenax/auto`; it is mapped to the configured upstream model.
    """
    for header in _UNSUPPORTED_HEADERS:
        if header in request.headers:
            raise GatewayError(
                ErrorCode.UNSUPPORTED_FEATURE,
                f"The {header} header is not supported in this build.",
            )
    if body.stream:
        raise GatewayError(
            ErrorCode.UNSUPPORTED_FEATURE,
            "Streaming responses are not available in this build. Send stream=false.",
        )
    if body.model != SUPPORTED_MODEL:
        raise GatewayError(
            ErrorCode.UNKNOWN_MODEL_ALIAS,
            f'Unknown model alias. Only "{SUPPORTED_MODEL}" is available in this build.',
        )

    dev_upstream: DevUpstream = request.app.state.dev_upstream
    return await dev_upstream.chat_completion(body)
