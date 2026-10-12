"""Scenario registry: how the mock turns a validated request into a response.

Phase 0 registers a single scenario, ``success``. The route in ``main.py``
already dispatches through ``resolve_scenario``, and scenarios are async and
return a Starlette ``Response``, so the failure and streaming fixtures from
SPEC.md section 6.3 (delay, 429, 5xx, malformed body, disconnect, SSE chunks)
become new entries here without changing the route.
"""

from collections.abc import Awaitable, Callable

from fastapi.responses import JSONResponse
from starlette.responses import Response

from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    ResponseMessage,
    Usage,
)

FIXED_CONTENT = "This is a deterministic response from mock-llm."
FIXED_ID = "chatcmpl-mock-0001"
FIXED_MODEL = "mock-llm-1"
FIXED_CREATED = 1767225600  # 2026-01-01T00:00:00Z

Scenario = Callable[[ChatCompletionRequest], Awaitable[Response]]


async def success(request: ChatCompletionRequest) -> Response:
    """Always the same valid, non-streaming Chat Completions response."""
    body = ChatCompletionResponse(
        id=FIXED_ID,
        object="chat.completion",
        created=FIXED_CREATED,
        model=FIXED_MODEL,
        choices=[
            Choice(
                index=0,
                message=ResponseMessage(role="assistant", content=FIXED_CONTENT),
                finish_reason="stop",
            )
        ],
        usage=Usage(prompt_tokens=12, completion_tokens=8, total_tokens=20),
    )
    return JSONResponse(body.model_dump())


SCENARIOS: dict[str, Scenario] = {"success": success}


def resolve_scenario(request: ChatCompletionRequest) -> Scenario:
    """Pick the scenario for a request. Phase 0: every request gets ``success``."""
    return SCENARIOS["success"]
