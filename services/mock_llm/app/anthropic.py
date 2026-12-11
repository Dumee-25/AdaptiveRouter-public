"""An Anthropic Messages-shaped endpoint, so the gateway's native adapter has an upstream.

Shapes follow the public Messages API: ``POST /v1/messages`` with ``x-api-key``
and ``anthropic-version`` headers, a ``message`` body, and named SSE events
(``message_start``, ``content_block_delta``, ..., ``message_stop``). The content
is the same fixed text as the OpenAI-style endpoint; nothing here is a real model.

| model                     | non-streaming                 | streaming                       |
|---------------------------|-------------------------------|---------------------------------|
| ``mock-llm-1``            | fixed message                 | fixed message, word by word     |
| ``mock-error-429``        | 429 ``rate_limit_error``      | the same, before any byte       |
| ``mock-error-503``        | 503 ``api_error``             | the same                        |
| ``mock-overloaded``       | 529 ``overloaded_error``      | the same                        |
| ``mock-error-400``        | 400 ``invalid_request_error`` | the same                        |
| ``mock-stream-error``     | fixed message                 | an error event, no text         |
| ``mock-stream-interrupt`` | fixed message                 | 2 deltas, then the drop         |
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from app.scenarios import FIXED_CONTENT, SSE_HEADERS, fixed_tokens
from app.stats import STATS

MESSAGE_ID = "msg_mock_0001"
INPUT_TOKENS = 12
OUTPUT_TOKENS = 8


class AnthropicMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = None


class MessagesRequest(BaseModel):
    """What the mock needs to see to treat a request as a Messages call."""

    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1)
    messages: list[AnthropicMessage] = Field(min_length=1)
    max_tokens: int = Field(ge=1)
    stream: bool = False


Scenario = Callable[[MessagesRequest], Awaitable[Response]]


def error(status: int, kind: str, message: str, *, retry_after: int | None = None) -> JSONResponse:
    headers = {"retry-after": str(retry_after)} if retry_after is not None else None
    body = {"type": "error", "error": {"type": kind, "message": message}}
    return JSONResponse(body, status_code=status, headers=headers)


def event(kind: str, **fields: object) -> bytes:
    payload = json.dumps({"type": kind, **fields}, separators=(",", ":"))
    return f"event: {kind}\ndata: {payload}\n\n".encode()


def _message(request: MessagesRequest) -> dict[str, object]:
    return {
        "id": MESSAGE_ID,
        "type": "message",
        "role": "assistant",
        "model": request.model,
        "content": [{"type": "text", "text": FIXED_CONTENT}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
    }


async def _events(
    request: MessagesRequest, *, interrupt_after: int | None = None, error_first: bool = False
) -> AsyncIterator[bytes]:
    STATS.streams_started += 1
    completed = False
    try:
        start = _message(request) | {"content": [], "stop_reason": None}
        start["usage"] = {"input_tokens": INPUT_TOKENS, "output_tokens": 1}
        yield event("message_start", message=start)
        if error_first:
            yield event("error", error={"type": "overloaded_error", "message": "Overloaded"})
            return
        yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        yield event("ping")
        for index, token in enumerate(fixed_tokens()):
            if interrupt_after is not None and index >= interrupt_after:
                raise ConnectionAbortedError("mock-llm: simulated connection loss")
            yield event("content_block_delta", index=0, delta={"type": "text_delta", "text": token})
        yield event("content_block_stop", index=0)
        yield event(
            "message_delta",
            delta={"stop_reason": "end_turn", "stop_sequence": None},
            usage={"output_tokens": OUTPUT_TOKENS},
        )
        yield event("message_stop")
        completed = True
    except asyncio.CancelledError:
        STATS.stream_disconnects += 1
        raise
    finally:
        if completed:
            STATS.streams_completed += 1


def _stream(events: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream", headers=SSE_HEADERS)


async def success(request: MessagesRequest) -> Response:
    if request.stream:
        return _stream(_events(request))
    return JSONResponse(_message(request))


def failing(status: int, kind: str, message: str, *, retry_after: int | None = None) -> Scenario:
    async def scenario(request: MessagesRequest) -> Response:
        return error(status, kind, message, retry_after=retry_after)

    return scenario


async def stream_error(request: MessagesRequest) -> Response:
    if not request.stream:
        return JSONResponse(_message(request))
    return _stream(_events(request, error_first=True))


async def stream_interrupt(request: MessagesRequest) -> Response:
    if not request.stream:
        return JSONResponse(_message(request))
    return _stream(_events(request, interrupt_after=2))


SCENARIOS: dict[str, Scenario] = {
    "mock-llm-1": success,
    "mock-error-429": failing(429, "rate_limit_error", "Rate limit reached.", retry_after=1),
    "mock-error-503": failing(503, "api_error", "The service is unavailable."),
    "mock-overloaded": failing(529, "overloaded_error", "Overloaded"),
    "mock-error-400": failing(400, "invalid_request_error", "The request was rejected."),
    "mock-stream-error": stream_error,
    "mock-stream-interrupt": stream_interrupt,
}


def resolve(request: MessagesRequest) -> Scenario | None:
    return SCENARIOS.get(request.model)
