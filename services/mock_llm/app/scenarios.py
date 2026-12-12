"""Scenario registry: how the mock turns a validated request into a response.

The scenario is chosen by the request's ``model``, so a gateway deployment that
points at ``mock-error-503`` always gets a 503. This is the fixture set from
SPEC.md section 6.3: success, streaming, delayed responses, 429, 5xx, rejected
requests, malformed output, and streams that stop part-way.

| model                  | non-streaming              | streaming                              |
|------------------------|----------------------------|----------------------------------------|
| ``mock-llm-1``         | fixed completion           | fixed completion, word by word         |
| ``mock-error-429``     | 429 with ``Retry-After``   | the same, before any stream byte       |
| ``mock-error-503``     | 503                        | the same                               |
| ``mock-error-400``     | 400                        | the same                               |
| ``mock-slow``          | fixed completion, delayed  | delayed first byte                     |
| ``mock-malformed``     | 200, body is not JSON      | an event whose data is not JSON        |
| ``mock-stream-interrupt`` | fixed completion        | 2 chunks, then the connection drops    |
| ``mock-stream-no-done``| fixed completion           | 2 chunks, then a clean end, no [DONE]  |
| ``mock-stream-slow``   | fixed completion           | 100 chunks, 0.2 s apart                |
| ``mock-labeler``       | a support-intent label     | the label as one chunk                 |
| ``mock-labeler-noisy`` | the label, wrong for ~1/4  | the same                               |

The two labelers exist for Tenax Lab's evaluation runs (ADR 0031): a quality gate
needs a deployment whose answers can be scored, deterministically, against expected
labels. ``mock-labeler`` answers with a keyword rule over the last user message
(``billing``, ``account``, ``technical`` or ``other``); ``mock-labeler-noisy`` gives the
same answer except for messages whose SHA-256 starts with a byte divisible by 4, where
it gives the next label instead. Both are synthetic stand-ins, not models: they make
pass rates reproducible, nothing more.
"""

import asyncio
import hashlib
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi.responses import JSONResponse, StreamingResponse
from starlette.responses import Response

from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    ResponseMessage,
    Usage,
)
from app.stats import STATS

FIXED_CONTENT = "This is a deterministic response from mock-llm."
FIXED_ID = "chatcmpl-mock-0001"
FIXED_MODEL = "mock-llm-1"
FIXED_CREATED = 1767225600  # 2026-01-01T00:00:00Z
FIXED_USAGE = Usage(prompt_tokens=12, completion_tokens=8, total_tokens=20)

# How long ``mock-slow`` waits before answering. A module constant so tests can shorten it.
SLOW_SECONDS = 5.0
SLOW_STREAM_CHUNKS = 100
SLOW_STREAM_DELAY_SECONDS = 0.2

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

Scenario = Callable[[ChatCompletionRequest], Awaitable[Response]]


def fixed_tokens() -> list[str]:
    """The fixed content as stream deltas that concatenate back to it exactly."""
    first, *rest = FIXED_CONTENT.split(" ")
    return [first, *(f" {word}" for word in rest)]


def sse(payload: object) -> bytes:
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"


def _chunk(
    delta: dict[str, str], finish_reason: str | None = None, *, model: str = FIXED_MODEL
) -> dict[str, object]:
    return {
        "id": FIXED_ID,
        "object": "chat.completion.chunk",
        "created": FIXED_CREATED,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


async def stream_events(
    request: ChatCompletionRequest,
    *,
    tokens: list[str],
    delay_seconds: float = 0.0,
    interrupt_after: int | None = None,
    abort: bool = False,
    usage: Usage = FIXED_USAGE,
    model: str = FIXED_MODEL,
) -> AsyncIterator[bytes]:
    """Yield an SSE stream, optionally stopping part-way.

    ``interrupt_after`` stops after that many content chunks: with ``abort`` the
    connection is dropped (a transport error), otherwise the stream just ends
    without ``[DONE]``. A client that goes away cancels this generator, which is
    counted as a disconnect.
    """
    STATS.streams_started += 1
    completed = False
    try:
        yield sse(_chunk({"role": "assistant", "content": ""}, model=model))
        for index, token in enumerate(tokens):
            if interrupt_after is not None and index >= interrupt_after:
                if abort:
                    raise ConnectionAbortedError("mock-llm: simulated connection loss")
                return
            if delay_seconds:
                await asyncio.sleep(delay_seconds)
            yield sse(_chunk({"content": token}, model=model))
        yield sse(_chunk({}, finish_reason="stop", model=model))
        options = request.stream_options
        if options is not None and options.include_usage:
            usage_chunk = {**_chunk({}, model=model), "choices": [], "usage": usage.model_dump()}
            yield sse(usage_chunk)
        yield b"data: [DONE]\n\n"
        completed = True
    except asyncio.CancelledError:
        STATS.stream_disconnects += 1
        raise
    finally:
        if completed:
            STATS.streams_completed += 1


def _sse_response(events: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream", headers=SSE_HEADERS)


def _completion_response(
    content: str = FIXED_CONTENT, *, usage: Usage = FIXED_USAGE, model: str = FIXED_MODEL
) -> JSONResponse:
    body = ChatCompletionResponse(
        id=FIXED_ID,
        object="chat.completion",
        created=FIXED_CREATED,
        model=model,
        choices=[
            Choice(
                index=0,
                message=ResponseMessage(role="assistant", content=content),
                finish_reason="stop",
            )
        ],
        usage=usage,
    )
    return JSONResponse(body.model_dump())


async def success(request: ChatCompletionRequest) -> Response:
    """Always the same valid Chat Completions response, streamed or not."""
    if request.stream:
        return _sse_response(stream_events(request, tokens=fixed_tokens()))
    return _completion_response()


def _error(status: int, message: str, code: str, *, retry_after: int | None = None) -> Scenario:
    async def scenario(request: ChatCompletionRequest) -> Response:
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
        body = {"error": {"message": message, "type": "mock_error", "param": None, "code": code}}
        return JSONResponse(body, status_code=status, headers=headers)

    return scenario


async def slow(request: ChatCompletionRequest) -> Response:
    await asyncio.sleep(SLOW_SECONDS)
    return await success(request)


async def malformed(request: ChatCompletionRequest) -> Response:
    if request.stream:
        garbage = _sse_response(_one_event(b"data: {this is not json}\n\n"))
        return garbage
    return Response(content=b"this is not json", media_type="application/json")


async def _one_event(event: bytes) -> AsyncIterator[bytes]:
    yield event


async def stream_interrupt(request: ChatCompletionRequest) -> Response:
    if not request.stream:
        return _completion_response()
    events = stream_events(request, tokens=fixed_tokens(), interrupt_after=2, abort=True)
    return _sse_response(events)


async def stream_no_done(request: ChatCompletionRequest) -> Response:
    if not request.stream:
        return _completion_response()
    return _sse_response(stream_events(request, tokens=fixed_tokens(), interrupt_after=2))


async def stream_slow(request: ChatCompletionRequest) -> Response:
    if not request.stream:
        return _completion_response()
    events = stream_events(
        request, tokens=["tok"] * SLOW_STREAM_CHUNKS, delay_seconds=SLOW_STREAM_DELAY_SECONDS
    )
    return _sse_response(events)


LABELS = ("billing", "account", "technical", "other")
# First matching rule wins; the order is part of the fixture.
LABEL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("billing", ("invoice", "refund", "charge", "payment", "billing", "price", "subscription")),
    ("account", ("password", "login", "log in", "sign in", "account", "username", "email")),
    ("technical", ("error", "crash", "bug", "slow", "timeout", "api", "install", "broken")),
)


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [part.get("text") for part in content if isinstance(part, dict)]
        return " ".join(part for part in parts if isinstance(part, str))
    return ""


def label_for(text: str) -> str:
    """The keyword rule's label for one message."""
    lowered = text.lower()
    for label, words in LABEL_RULES:
        if any(word in lowered for word in words):
            return label
    return "other"


def noisy_label_for(text: str) -> str:
    """The same label, except for about a quarter of messages, chosen by hash."""
    label = label_for(text)
    if hashlib.sha256(text.encode("utf-8")).digest()[0] % 4 == 0:
        return LABELS[(LABELS.index(label) + 1) % len(LABELS)]
    return label


def _labeler(rule: Callable[[str], str]) -> Scenario:
    async def scenario(request: ChatCompletionRequest) -> Response:
        users = [message for message in request.messages if message.role == "user"]
        label = rule(_text(users[-1].content) if users else "")
        chars = sum(len(_text(message.content)) for message in request.messages)
        usage = Usage(
            prompt_tokens=max(1, math.ceil(chars / 4)),
            completion_tokens=1,
            total_tokens=max(1, math.ceil(chars / 4)) + 1,
        )
        if request.stream:
            events = stream_events(request, tokens=[label], usage=usage, model=request.model)
            return _sse_response(events)
        return _completion_response(label, usage=usage, model=request.model)

    return scenario


SCENARIOS: dict[str, Scenario] = {
    FIXED_MODEL: success,
    "mock-error-429": _error(429, "Rate limit reached.", "rate_limit_exceeded", retry_after=1),
    "mock-error-503": _error(503, "The server is overloaded.", "server_overloaded"),
    "mock-error-400": _error(400, "The request was rejected.", "invalid_request"),
    "mock-slow": slow,
    "mock-malformed": malformed,
    "mock-stream-interrupt": stream_interrupt,
    "mock-stream-no-done": stream_no_done,
    "mock-stream-slow": stream_slow,
    "mock-labeler": _labeler(label_for),
    "mock-labeler-noisy": _labeler(noisy_label_for),
}


def resolve_scenario(request: ChatCompletionRequest) -> Scenario | None:
    """The scenario for ``request.model``, or ``None`` for an unknown model."""
    return SCENARIOS.get(request.model)
