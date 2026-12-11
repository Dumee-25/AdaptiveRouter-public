"""The SSE relay (SPEC.md section 5.6).

The contract with the client:

- Chunks are forwarded in order, as ``data: {json}`` events, and a stream that
  finishes normally ends with ``data: [DONE]``.
- The upstream is connected and its first chunk read *before* any response byte
  is sent, so a failure up to that point is an ordinary JSON error with a real
  HTTP status, and another eligible deployment may still be tried (pre-stream
  fallback, ``app/execution/attempts.py``).
- After the first chunk the status is committed. A failure then ends the stream
  with one ``data: {"error": {...}}`` event (code ``STREAM_INTERRUPTED``) and **no**
  ``[DONE]``, so a truncated stream is never mistaken for a complete one. The
  official OpenAI SDKs raise on such an event. Nothing from another model is
  ever spliced in.
- Nothing is buffered: a chunk is written as soon as it arrives, and a slow
  client slows the upstream read (backpressure) rather than growing a queue.
- If the client goes away the upstream connection is closed immediately.
- The completion callback runs exactly once, whatever happened: after the last
  chunk, after a failure, after a disconnect, and even when the client went away
  before the body was ever read (``RelayResponse``). It releases what the request
  holds (a concurrency slot, a budget reservation) and meters the attempt.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.errors import ErrorCode, error_body
from app.providers.base import (
    Deployment,
    PreparedRequest,
    ProviderAdapter,
    ProviderError,
    ProviderErrorKind,
    StreamChunk,
    Usage,
)

logger = logging.getLogger("tenax.gateway.stream")

DONE_EVENT = b"data: [DONE]\n\n"
INTERRUPTED_MESSAGE = "The stream was interrupted before it completed."
TOO_LONG_MESSAGE = "The stream exceeded the maximum duration."
TOO_LONG_FAILURE = "exceeded the maximum stream duration"


class _StreamTooLong(Exception):
    """Raised inside the relay when the stream exceeds its maximum duration."""


@dataclass(slots=True)
class StreamOutcome:
    """What happened to one stream, filled in by the relay (for the access log)."""

    chunks: int = 0
    completed: bool = False
    client_disconnected: bool = False
    failure: str | None = None
    usage: Usage | None = None


class Finish:
    """Runs a stream's completion callback once, however many paths reach it."""

    def __init__(self, callback: Callable[[StreamOutcome], Awaitable[None]]) -> None:
        self._callback = callback
        self.done = False

    async def __call__(self, outcome: StreamOutcome) -> None:
        if self.done:
            return
        self.done = True
        try:
            await self._callback(outcome)
        except Exception:  # cleanup must never mask the real outcome
            logger.exception("finishing a stream failed")


def encode_event(payload: Mapping[str, Any]) -> bytes:
    return (
        b"data: "
        + json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        + b"\n\n"
    )


def _is_usage_only(chunk: StreamChunk) -> bool:
    return chunk.usage is not None and not chunk.payload.get("choices")


async def open_stream(
    adapter: ProviderAdapter, deployment: Deployment, prepared: PreparedRequest
) -> tuple[StreamChunk, AsyncIterator[StreamChunk]]:
    """Connect and wait for the first chunk.

    Raises ``ProviderError`` if the upstream fails or is too slow, which happens
    before the client has been sent anything.
    """
    events = adapter.stream(prepared, deployment)
    try:
        async with asyncio.timeout(deployment.first_byte_timeout_seconds):
            first = await anext(events)
    except TimeoutError as exc:
        raise ProviderError(
            ProviderErrorKind.TIMEOUT, detail="no first chunk in time", retryable=True
        ) from exc
    except StopAsyncIteration as exc:
        raise ProviderError(
            ProviderErrorKind.INVALID_RESPONSE, detail="empty stream", retryable=False
        ) from exc
    return first, events


async def relay(
    first: StreamChunk,
    events: AsyncIterator[StreamChunk],
    *,
    request_id: str,
    include_usage: bool,
    max_seconds: float,
    outcome: StreamOutcome,
    on_finish: Callable[[StreamOutcome], Awaitable[None]],
) -> AsyncIterator[bytes]:
    """Yield the response body for an already-opened upstream stream."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    pending: StreamChunk | None = first
    try:
        while True:
            if pending is None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise _StreamTooLong
                try:
                    async with asyncio.timeout(remaining):
                        pending = await anext(events)
                except StopAsyncIteration:
                    break  # the adapter only ends cleanly after [DONE]
                except TimeoutError as exc:
                    raise _StreamTooLong from exc

            chunk, pending = pending, None
            outcome.chunks += 1
            if chunk.usage is not None:
                outcome.usage = chunk.usage
            # A usage-only chunk was requested for metering. Forward it only if
            # the client asked for it, so strict clients never see a surprise chunk.
            if include_usage or not _is_usage_only(chunk):
                yield encode_event(chunk.payload)

        yield DONE_EVENT
        outcome.completed = True
    except ProviderError as exc:
        outcome.failure = exc.detail
        yield _error_event(request_id, INTERRUPTED_MESSAGE)
    except _StreamTooLong:
        outcome.failure = TOO_LONG_FAILURE
        yield _error_event(request_id, TOO_LONG_MESSAGE)
    except (asyncio.CancelledError, GeneratorExit):
        # The client went away. Re-raise so the response task ends.
        outcome.client_disconnected = True
        raise
    finally:
        # Close the upstream connection even when this task is being cancelled.
        with anyio.CancelScope(shield=True):
            await _close(events)
            await on_finish(outcome)


class RelayResponse(StreamingResponse):
    """The SSE response, with a cleanup that runs even if its body was never read.

    A client that disconnects before the first body byte is written cancels the
    response before the relay generator starts, and a generator that never started
    runs no ``finally``. This closes the upstream stream and finishes the request
    in that case too, so nothing it holds is left to expire.
    """

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        events: AsyncIterator[StreamChunk],
        finish: Finish,
        headers: Mapping[str, str],
    ) -> None:
        super().__init__(content, media_type="text/event-stream", headers=headers)
        self._events = events
        self._finish = finish

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if not self._finish.done:
                with anyio.CancelScope(shield=True):
                    await _close(self._events)
                    await self._finish(StreamOutcome(client_disconnected=True))


def _error_event(request_id: str, message: str) -> bytes:
    body = error_body(ErrorCode.STREAM_INTERRUPTED, message, request_id)
    return encode_event(body.model_dump(mode="json"))


async def _close(events: AsyncIterator[StreamChunk]) -> None:
    aclose = getattr(events, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:  # cleanup must never mask the real outcome
            logger.warning("closing the upstream stream failed", exc_info=True)
