"""HTTP plumbing shared by the adapters: bounded reads, SSE framing, error mapping.

Nothing here knows a provider's message format. Each adapter decides what a body
or an event means; this module only makes sure reading it is bounded and that a
transport failure is classified the same way everywhere.
"""

import time
from collections.abc import AsyncIterator, Mapping
from typing import TypeGuard

import httpx2

from app.providers.base import Deployment, ProbeOutcome, ProviderError, ProviderErrorKind

DEFAULT_MAX_EVENT_BYTES = 1_048_576


def is_count(value: object) -> TypeGuard[int]:
    """A token count: an int that is not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def parse_retry_after(value: str | None) -> float | None:
    """Seconds from a numeric ``Retry-After``; None for an HTTP-date or anything else."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # an HTTP-date; not worth parsing for a hint
    return seconds if seconds >= 0 else None


def timeout_for(deployment: Deployment, *, read_seconds: float) -> httpx2.Timeout:
    connect = deployment.connect_timeout_seconds
    return httpx2.Timeout(connect=connect, read=read_seconds, write=connect, pool=connect)


async def read_capped(response: httpx2.Response, *, max_bytes: int) -> bytes:
    parts: list[bytes] = []
    total = 0
    async for part in response.aiter_bytes():
        total += len(part)
        if total > max_bytes:
            raise ProviderError(
                ProviderErrorKind.INVALID_RESPONSE,
                detail=f"upstream response exceeded {max_bytes} bytes",
                retryable=False,
            )
        parts.append(part)
    return b"".join(parts)


def status_error(response: httpx2.Response, *, unavailable: frozenset[int] = frozenset()) -> None:
    """Raise the classified error for a non-2xx response; return for a 2xx.

    408 is a timeout; 429, 5xx and any status in ``unavailable`` (a provider's own
    "overloaded" code) mean unavailable; both are retryable. Anything else is a
    rejection. Only the status is recorded: upstream bodies can echo request
    content. An error response means the upstream did not run the request, so it
    used no tokens.
    """
    status = response.status_code
    if 200 <= status < 300:
        return
    retry_after = parse_retry_after(response.headers.get("retry-after"))
    if status == 408:
        kind, retryable = ProviderErrorKind.TIMEOUT, True
    elif status == 429 or status >= 500 or status in unavailable:
        kind, retryable = ProviderErrorKind.UNAVAILABLE, True
    else:
        kind, retryable = ProviderErrorKind.REJECTED, False
    raise ProviderError(
        kind,
        detail=f"upstream returned {status}",
        retryable=retryable,
        upstream_status=status,
        retry_after_seconds=retry_after,
        may_have_used_tokens=False,
    )


def classify_transport_error(error: Exception) -> ProviderError:
    """The classified form of an exception raised while talking to an upstream.

    A failure to connect cannot have used tokens; any later failure might have,
    because the request may already be running upstream.
    """
    if isinstance(error, ProviderError):
        return error
    connect_phase = isinstance(error, httpx2.ConnectError | httpx2.ConnectTimeout)
    if isinstance(error, httpx2.TimeoutException):
        return ProviderError(
            ProviderErrorKind.TIMEOUT,
            detail=type(error).__name__,
            retryable=True,
            may_have_used_tokens=not connect_phase,
        )
    if isinstance(error, httpx2.TransportError):
        return ProviderError(
            ProviderErrorKind.UNAVAILABLE,
            detail=type(error).__name__,
            retryable=True,
            may_have_used_tokens=not connect_phase,
        )
    return ProviderError(
        ProviderErrorKind.UNAVAILABLE, detail=type(error).__name__, retryable=False
    )


async def sse_data(
    response: httpx2.Response, *, max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES
) -> AsyncIterator[str]:
    """The ``data`` payload of each server-sent event.

    Comment lines (``:``) and fields other than ``data`` (``event``, ``id``) are
    ignored: both supported protocols repeat the event type inside the data.
    Memory is bounded: one event larger than the limit is rejected, not buffered.
    """
    buffer = bytearray()
    data_lines: list[str] = []
    pending_bytes = 0

    def feed(raw: bytes) -> str | None:
        nonlocal pending_bytes
        try:
            line = raw.rstrip(b"\r").decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProviderError(
                ProviderErrorKind.INVALID_RESPONSE,
                detail="event is not valid UTF-8",
                retryable=False,
            ) from exc
        if not line:
            if not data_lines:
                return None
            event = "\n".join(data_lines)
            data_lines.clear()
            pending_bytes = 0
            return event
        if line.startswith(":"):
            return None
        field, _, value = line.partition(":")
        if field == "data":
            value = value.removeprefix(" ")
            pending_bytes += len(value)
            if pending_bytes > max_event_bytes:
                raise ProviderError(
                    ProviderErrorKind.INVALID_RESPONSE,
                    detail=f"event exceeded {max_event_bytes} bytes",
                    retryable=False,
                )
            data_lines.append(value)
        return None

    async for part in response.aiter_bytes():
        buffer += part
        while (newline := buffer.find(b"\n")) != -1:
            raw = bytes(buffer[:newline])
            del buffer[: newline + 1]
            event = feed(raw)
            if event is not None:
                yield event
        if len(buffer) > max_event_bytes:
            raise ProviderError(
                ProviderErrorKind.INVALID_RESPONSE,
                detail=f"event exceeded {max_event_bytes} bytes",
                retryable=False,
            )

    if buffer:
        feed(bytes(buffer))
    if data_lines:
        yield "\n".join(data_lines)


async def probe_get(
    client: httpx2.AsyncClient, url: str, *, headers: Mapping[str, str], limits: httpx2.Timeout
) -> ProbeOutcome:
    """GET a token-free endpoint (a model list) and map only its status.

    It exercises the network path, TLS and authentication, which is what
    "verified" has to mean, without spending tokens. The body is neither needed
    nor trusted, and it is never returned.
    """
    started = time.monotonic()
    try:
        async with client.stream("GET", url, headers=dict(headers), timeout=limits) as response:
            status = response.status_code
    except httpx2.TimeoutException:
        return ProbeOutcome(ok=False, error_code="UPSTREAM_TIMEOUT")
    except httpx2.HTTPError:
        return ProbeOutcome(ok=False, error_code="UPSTREAM_UNREACHABLE")
    latency_ms = int((time.monotonic() - started) * 1000)

    if 200 <= status < 300:
        return ProbeOutcome(ok=True, latency_ms=latency_ms)
    if status in (401, 403):
        return ProbeOutcome(
            ok=False, latency_ms=latency_ms, error_code="UPSTREAM_REJECTED_CREDENTIAL"
        )
    if status in (404, 405, 501):  # reachable, but cannot be checked this way
        return ProbeOutcome(
            ok=False, latency_ms=latency_ms, error_code="UPSTREAM_PROBE_UNSUPPORTED"
        )
    if status == 408 or status == 429 or status >= 500:
        return ProbeOutcome(ok=False, latency_ms=latency_ms, error_code="UPSTREAM_UNAVAILABLE")
    return ProbeOutcome(ok=False, latency_ms=latency_ms, error_code="UPSTREAM_REJECTED")
