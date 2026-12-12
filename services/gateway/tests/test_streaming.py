"""The SSE relay, driven at the ASGI level so timing and disconnects are observable."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI

from app.providers.base import Capabilities
from tests.conftest import (
    AUTH,
    USAGE_CHUNK,
    AsgiCall,
    RecordingLedger,
    RecordingWriter,
    UpstreamLog,
    catalog_of,
    delta_chunk,
    deployment_id_for,
    event_stream_response,
    make_catalog,
    make_deployment,
    sse_event,
    sse_events,
)

pytestmark = pytest.mark.anyio

RunningApp = Callable[..., Any]

STREAM_REQUEST: dict[str, Any] = {
    "model": "tenax/auto",
    "messages": [{"role": "user", "content": "Say hello."}],
    "stream": True,
}


def content_of(events: list[str]) -> str:
    chunks = [json.loads(e) for e in events if e != "[DONE]"]
    return "".join(
        c["choices"][0]["delta"].get("content") or "" for c in chunks if c.get("choices")
    )


async def stream_call(app: FastAPI, **body: Any) -> AsgiCall:
    call = AsgiCall(app, {**STREAM_REQUEST, **body}, AUTH)
    return await call.start()


def simple_stream(*events: bytes) -> Callable[[httpx2.Request], httpx2.Response]:
    async def body() -> AsyncIterator[bytes]:
        for event in events:
            yield event

    return lambda request: event_stream_response(body())


# --- the normal path --------------------------------------------------------


async def test_chunks_are_relayed_in_order_and_end_with_done(running_app: RunningApp) -> None:
    handler = simple_stream(
        sse_event(delta_chunk("Hel")), sse_event(delta_chunk("lo")), sse_event("[DONE]")
    )
    app = await running_app(handler)

    call = await stream_call(app)
    body = await call.read_all()

    assert call.status == 200
    assert call.headers["content-type"].startswith("text/event-stream")
    assert call.headers["cache-control"] == "no-cache"
    assert call.headers["x-accel-buffering"] == "no"
    assert call.headers["x-tenax-request-id"].startswith("req_")
    events = sse_events(body)
    assert events[-1] == "[DONE]"
    assert content_of(events) == "Hello"
    await call.close()


async def test_a_chunk_reaches_the_client_before_the_upstream_has_finished(
    running_app: RunningApp,
) -> None:
    release = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("first"))
        await release.wait()  # the upstream is still going
        yield sse_event(delta_chunk(" second"))
        yield sse_event("[DONE]")

    app = await running_app(lambda request: event_stream_response(body()))

    call = await stream_call(app)
    first = await call.next_chunk(wait=2.0)  # would hang if the relay buffered

    assert first is not None
    assert content_of(sse_events(first)) == "first"
    assert not release.is_set()

    release.set()
    rest = await call.read_all()
    assert content_of(sse_events(rest)) == " second"
    await call.close()


async def test_the_upstream_is_asked_to_stream_with_usage(running_app: RunningApp) -> None:
    upstream = UpstreamLog(simple_stream(sse_event(delta_chunk("x")), sse_event("[DONE]")))
    app = await running_app(upstream)

    call = await stream_call(app)
    await call.read_all()

    sent = upstream.bodies[0]
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}
    assert upstream.requests[0].headers["accept"] == "text/event-stream"
    await call.close()


async def test_a_usage_chunk_is_withheld_unless_the_client_asked(running_app: RunningApp) -> None:
    handler = simple_stream(
        sse_event(delta_chunk("hi")), sse_event(USAGE_CHUNK), sse_event("[DONE]")
    )
    app = await running_app(handler)

    call = await stream_call(app)
    events = sse_events(await call.read_all())

    assert len(events) == 2  # one content chunk and [DONE]
    assert all("usage" not in e for e in events)
    await call.close()


async def test_a_usage_chunk_is_forwarded_when_the_client_asked(running_app: RunningApp) -> None:
    handler = simple_stream(
        sse_event(delta_chunk("hi")), sse_event(USAGE_CHUNK), sse_event("[DONE]")
    )
    app = await running_app(handler)

    call = await stream_call(app, stream_options={"include_usage": True})
    events = sse_events(await call.read_all())

    assert json.loads(events[1])["usage"]["total_tokens"] == 7
    assert events[-1] == "[DONE]"
    await call.close()


# --- failure before the first chunk: a normal JSON error --------------------


async def test_an_upstream_error_before_the_first_chunk_is_a_json_503(
    running_app: RunningApp,
) -> None:
    app = await running_app(lambda request: httpx2.Response(503, text="overloaded"))

    call = await stream_call(app)
    body = await call.read_all()

    assert call.status == 503
    assert call.headers["content-type"].startswith("application/json")
    error = json.loads(body)["error"]
    assert error["code"] == "UPSTREAM_UNAVAILABLE"
    assert error["request_id"] == call.headers["x-tenax-request-id"]
    await call.close()


async def test_a_slow_first_chunk_is_a_json_504(running_app: RunningApp) -> None:
    async def never() -> AsyncIterator[bytes]:
        await asyncio.sleep(30)
        yield b""

    slow = make_deployment("mock-ok", first_byte_timeout_seconds=0.15, connect_timeout_seconds=0.1)
    app = await running_app(
        lambda request: event_stream_response(never()),
        catalog=catalog_of(slow),
    )

    call = await stream_call(app)
    body = await call.read_all()

    assert call.status == 504
    assert json.loads(body)["error"]["code"] == "UPSTREAM_TIMEOUT"
    await call.close()


async def test_a_stream_the_deployment_cannot_do_is_refused_up_front(
    running_app: RunningApp,
) -> None:
    upstream = UpstreamLog(simple_stream(sse_event("[DONE]")))
    no_stream = make_deployment("no-stream", capabilities=Capabilities(chat=True))
    app = await running_app(upstream, catalog=make_catalog(no_stream))

    call = await stream_call(app, model="no-stream")
    body = await call.read_all()

    assert call.status == 400
    assert json.loads(body)["error"]["code"] == "UNSUPPORTED_FEATURE"
    assert upstream.requests == []
    await call.close()


# --- failure after the first chunk: an explicit error, never a splice -------


async def test_a_failure_mid_stream_ends_with_an_error_event_and_no_done(
    running_app: RunningApp,
) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("partial"))
        raise httpx2.ReadError("connection lost")

    app = await running_app(lambda request: event_stream_response(body()))

    call = await stream_call(app)
    raw = await call.read_all()

    assert call.status == 200  # committed before the failure
    events = sse_events(raw)
    assert "[DONE]" not in events
    assert content_of(events[:-1]) == "partial"
    error = json.loads(events[-1])["error"]
    assert error["code"] == "STREAM_INTERRUPTED"
    assert error["retryable"] is False
    assert error["request_id"] == call.headers["x-tenax-request-id"]
    assert "connection lost" not in raw.decode()
    await call.close()


@pytest.mark.parametrize(
    "tail",
    [
        b"",  # the upstream just stops: no [DONE]
        sse_event("{this is not json}"),
        sse_event({"error": {"message": "upstream fell over"}}),
    ],
)
async def test_other_ways_a_stream_goes_wrong_are_the_same_explicit_error(
    running_app: RunningApp, tail: bytes
) -> None:
    app = await running_app(simple_stream(sse_event(delta_chunk("a")), tail))

    call = await stream_call(app)
    events = sse_events(await call.read_all())

    assert "[DONE]" not in events
    assert json.loads(events[-1])["error"]["code"] == "STREAM_INTERRUPTED"
    await call.close()


async def test_no_other_content_is_appended_after_the_error(running_app: RunningApp) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("a"))
        raise httpx2.ReadError("boom")

    app = await running_app(lambda request: event_stream_response(body()))

    call = await stream_call(app)
    events = sse_events(await call.read_all())

    assert len(events) == 2  # the chunk, then the error: nothing else
    await call.close()


async def test_a_stream_that_runs_too_long_is_ended_with_an_error(
    running_app: RunningApp,
) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("a"))
        await asyncio.sleep(30)
        yield sse_event("[DONE]")

    app = await running_app(lambda request: event_stream_response(body()), stream_max_seconds=0.2)

    call = await stream_call(app)
    events = sse_events(await call.read_all(wait=3.0))

    error = json.loads(events[-1])["error"]
    assert error["code"] == "STREAM_INTERRUPTED"
    assert "maximum duration" in error["message"]
    assert "[DONE]" not in events
    await call.close()


# --- the client goes away ---------------------------------------------------


async def test_a_client_disconnect_closes_the_upstream_stream(running_app: RunningApp) -> None:
    upstream_closed = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        try:
            yield sse_event(delta_chunk("a"))
            await asyncio.sleep(30)  # the model is still generating
            yield sse_event("[DONE]")
        finally:
            upstream_closed.set()

    app = await running_app(lambda request: event_stream_response(body()))

    call = await stream_call(app)
    assert await call.next_chunk() is not None
    call.disconnect()

    await asyncio.wait_for(upstream_closed.wait(), timeout=3.0)
    await call.close()


async def test_a_disconnect_is_logged_as_such(
    running_app: RunningApp, caplog: pytest.LogCaptureFixture
) -> None:
    upstream_closed = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        try:
            yield sse_event(delta_chunk("a"))
            await asyncio.sleep(30)
        finally:
            upstream_closed.set()

    app = await running_app(lambda request: event_stream_response(body()))

    with caplog.at_level("INFO", logger="tenax.gateway.access"):
        call = await stream_call(app)
        await call.next_chunk()
        call.disconnect()
        await asyncio.wait_for(upstream_closed.wait(), timeout=3.0)
        await call.close()

    assert "outcome=client_disconnected" in caplog.text


# --- routing: what a stream carries and what it may teach ---------------------------------


async def test_a_streamed_response_carries_the_route_headers(running_app: RunningApp) -> None:
    app = await running_app(simple_stream(sse_event(delta_chunk("a")), sse_event("[DONE]")))

    call = await stream_call(app)
    await call.read_all()

    assert call.headers["x-tenax-route-id"].startswith("rt_")
    assert call.headers["x-tenax-policy-version"] == "test-policy@1"
    assert "x-tenax-model" not in call.headers  # opaque unless the gateway is set to name it
    await call.close()


async def test_a_completed_stream_with_reported_usage_feeds_the_average(
    running_app: RunningApp, writer: RecordingWriter
) -> None:
    handler = simple_stream(
        sse_event(delta_chunk("a")), sse_event(USAGE_CHUNK), sse_event("[DONE]")
    )
    app = await running_app(handler)

    call = await stream_call(app)
    await call.read_all()
    await app.state.recorder.drain()

    assert [(o.deployment_id, o.output_tokens) for o in writer.observations] == [
        (deployment_id_for("mock-ok"), 4)
    ]
    await call.close()


async def test_a_broken_stream_teaches_nothing(
    running_app: RunningApp, writer: RecordingWriter, ledger: RecordingLedger
) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("partial"))
        yield sse_event(USAGE_CHUNK)  # even a usage chunk does not count: it never finished
        raise httpx2.ReadError("connection lost")

    app = await running_app(lambda request: event_stream_response(body()))

    call = await stream_call(app)
    await call.read_all()
    await app.state.recorder.drain()

    assert writer.observations == []
    assert len(ledger.decisions) == 1  # the routing decision is still recorded
    await call.close()
