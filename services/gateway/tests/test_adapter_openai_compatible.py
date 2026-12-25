import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import httpx2
import pytest

from app.providers.base import (
    Capabilities,
    ChatRequest,
    Deployment,
    Message,
    PreparedRequest,
    ProviderError,
    ProviderErrorKind,
    StreamChunk,
    UnsupportedFeatureError,
    UsageSource,
)
from app.providers.openai_compatible import OpenAICompatibleAdapter

pytestmark = pytest.mark.anyio

COMPLETION: dict[str, Any] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "upstream-model",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
}

ALL = Capabilities(
    chat=True, streaming=True, stream_usage=True, system_messages=True, developer_role=True
)


def deployment(capabilities: Capabilities = ALL, api_key: str | None = None) -> Deployment:
    return Deployment(
        alias="test",
        provider_type="openai_compatible",
        base_url="http://upstream.test:9000",
        model="up-model",
        capabilities=capabilities,
        connect_timeout_seconds=1,
        first_byte_timeout_seconds=2,
        stream_idle_timeout_seconds=2,
        request_deadline_seconds=5,
        api_key=api_key,
    )


def chat(*roles: str, stream: bool = False, **kwargs: Any) -> ChatRequest:
    messages = tuple(Message(role, "hello") for role in (roles or ("user",)))  # type: ignore[arg-type]
    return ChatRequest(messages=messages, stream=stream, **kwargs)


def adapter_for(
    handler: Callable[[httpx2.Request], httpx2.Response], **kwargs: Any
) -> OpenAICompatibleAdapter:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return OpenAICompatibleAdapter(
        client, max_response_bytes=kwargs.pop("max_response", 4096), **kwargs
    )


def sse(*events: str | dict[str, Any], tail: bytes = b"") -> bytes:
    parts = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n".encode() for e in events]
    return b"".join(parts) + tail


def chunk(content: str) -> dict[str, Any]:
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": content}}],
    }


def stream_response(body: bytes | AsyncIterator[bytes], status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, headers={"content-type": "text/event-stream"}, content=body)


async def collect(adapter: OpenAICompatibleAdapter, request: ChatRequest) -> list[StreamChunk]:
    dep = deployment()
    prepared = adapter.prepare_request(request, dep)
    return [c async for c in adapter.stream(prepared, dep)]


async def failure_of(adapter: OpenAICompatibleAdapter, request: ChatRequest) -> ProviderError:
    with pytest.raises(ProviderError) as info:
        await collect(adapter, request)
    return info.value


# --- request shaping -------------------------------------------------------


def test_prepare_request_maps_the_supported_fields() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))
    request = chat("system", "user", max_tokens=50, temperature=0.2, top_p=0.9)

    prepared = adapter.prepare_request(request, deployment())

    assert prepared.path == "/v1/chat/completions"
    assert prepared.body == {
        "model": "up-model",
        "messages": [{"role": "system", "content": "hello"}, {"role": "user", "content": "hello"}],
        "stream": False,
        "max_tokens": 50,
        "temperature": 0.2,
        "top_p": 0.9,
    }
    assert prepared.headers["Accept"] == "application/json"
    assert "Authorization" not in prepared.headers


@pytest.mark.parametrize(
    ("base_url", "field"),
    [
        ("https://api.openai.com", "max_completion_tokens"),
        ("https://API.openai.com./", "max_completion_tokens"),
        ("https://eu.api.openai.com", "max_completion_tokens"),
        # every other server keeps the name it is known to understand
        ("http://host.docker.internal:11434", "max_tokens"),
        ("https://api.groq.com/openai", "max_tokens"),
        ("https://api.openai.com.example.test", "max_tokens"),
        ("https://notapi.openai.com", "max_tokens"),
    ],
)
def test_the_output_limit_uses_the_name_the_server_accepts(base_url: str, field: str) -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))
    target = replace(deployment(), base_url=base_url)

    limited = adapter.prepare_request(chat(max_tokens=50), target).body
    unlimited = adapter.prepare_request(chat(), target).body

    assert {k: v for k, v in limited.items() if k.startswith("max_")} == {field: 50}
    assert not any(k.startswith("max_") for k in unlimited)


def test_without_a_limit_the_reservation_bound_is_sent() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))
    openai = replace(deployment(), base_url="https://api.openai.com")

    bounded = replace(chat(), output_token_bound=321)
    asked_for_less = replace(chat(max_tokens=50), output_token_bound=321)

    assert adapter.prepare_request(bounded, deployment()).body["max_tokens"] == 321
    assert adapter.prepare_request(bounded, openai).body["max_completion_tokens"] == 321
    assert adapter.prepare_request(asked_for_less, deployment()).body["max_tokens"] == 50


def test_prepare_request_adds_the_credential_only_when_there_is_one() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))

    prepared = adapter.prepare_request(chat(), deployment(api_key="k-123"))

    assert prepared.headers["Authorization"] == "Bearer k-123"
    assert "k-123" not in repr(prepared)


def test_streaming_asks_for_usage_only_where_the_server_supports_it() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))

    supported = adapter.prepare_request(chat(stream=True), deployment())
    unsupported = adapter.prepare_request(
        chat(stream=True), deployment(Capabilities(chat=True, streaming=True))
    )

    assert supported.body["stream_options"] == {"include_usage": True}
    assert supported.headers["Accept"] == "text/event-stream"
    assert "stream_options" not in unsupported.body


@pytest.mark.parametrize(
    ("capabilities", "request_", "feature"),
    [
        (Capabilities(), chat(), "chat completions"),
        (Capabilities(chat=True), chat(stream=True), "streaming"),
        (Capabilities(chat=True), chat("system"), "system messages"),
        (Capabilities(chat=True, system_messages=True), chat("developer"), "developer role"),
    ],
)
def test_undeclared_capabilities_are_refused_before_anything_is_sent(
    capabilities: Capabilities, request_: ChatRequest, feature: str
) -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))

    with pytest.raises(UnsupportedFeatureError, match=feature):
        adapter.validate_capabilities(request_, deployment(capabilities))


def test_declared_capabilities_pass() -> None:
    adapter_for(lambda r: httpx2.Response(200)).validate_capabilities(
        chat("system", "developer", "user", stream=True), deployment()
    )


# --- non-streaming ---------------------------------------------------------


async def test_complete_returns_the_payload_and_reported_usage() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=COMPLETION)

    adapter = adapter_for(handler)
    dep = deployment()

    result = await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert result.payload == COMPLETION
    assert result.upstream_status == 200
    assert result.usage.source is UsageSource.REPORTED
    assert (result.usage.prompt_tokens, result.usage.completion_tokens) == (3, 4)
    assert str(seen[0].url) == "http://upstream.test:9000/v1/chat/completions"


async def test_missing_usage_is_unavailable_not_zero() -> None:
    body = {k: v for k, v in COMPLETION.items() if k != "usage"}
    adapter = adapter_for(lambda r: httpx2.Response(200, json=body))
    dep = deployment()

    result = await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert result.usage.source is UsageSource.UNAVAILABLE
    assert result.usage.total_tokens is None


@pytest.mark.parametrize(
    ("status", "kind", "retryable"),
    [
        (429, ProviderErrorKind.UNAVAILABLE, True),
        (500, ProviderErrorKind.UNAVAILABLE, True),
        (503, ProviderErrorKind.UNAVAILABLE, True),
        (408, ProviderErrorKind.TIMEOUT, True),
        (400, ProviderErrorKind.REJECTED, False),
        (401, ProviderErrorKind.REJECTED, False),
        (404, ProviderErrorKind.REJECTED, False),
        (302, ProviderErrorKind.REJECTED, False),
    ],
)
async def test_complete_classifies_http_statuses(
    status: int, kind: ProviderErrorKind, retryable: bool
) -> None:
    adapter = adapter_for(
        lambda r: httpx2.Response(status, json={"error": {"message": "secret internal detail"}})
    )
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.kind is kind
    assert info.value.retryable is retryable
    assert info.value.upstream_status == status
    assert "secret internal detail" not in info.value.detail


async def test_complete_reads_retry_after() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(429, headers={"Retry-After": "7"}))
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.retry_after_seconds == 7.0


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        (httpx2.ConnectTimeout("t"), ProviderErrorKind.TIMEOUT),
        (httpx2.ReadTimeout("t"), ProviderErrorKind.TIMEOUT),
        (httpx2.ConnectError("refused"), ProviderErrorKind.UNAVAILABLE),
        (httpx2.RemoteProtocolError("reset"), ProviderErrorKind.UNAVAILABLE),
    ],
)
async def test_complete_classifies_transport_errors(
    raised: Exception, kind: ProviderErrorKind
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise raised

    adapter = adapter_for(handler)
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.kind is kind
    assert info.value.retryable is True


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"id": "x", "object": "chat.completion"}',
        b'{"id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": []}',
        b'{"id": "x", "object": "text_completion", "created": 1, "model": "m", "choices": [{}]}',
    ],
)
async def test_complete_rejects_anything_that_is_not_a_completion(body: bytes) -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200, content=body))
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.kind is ProviderErrorKind.INVALID_RESPONSE


async def test_complete_bounds_the_response_size() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200, content=b"x" * 5000), max_response=1000)
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.kind is ProviderErrorKind.INVALID_RESPONSE
    assert "exceeded" in info.value.detail


# --- streaming -------------------------------------------------------------


async def test_stream_yields_chunks_and_stops_at_done() -> None:
    usage_chunk = {"id": "c1", "choices": [], "usage": COMPLETION["usage"]}
    body = sse(chunk("Hel"), chunk("lo"), usage_chunk, "[DONE]")
    adapter = adapter_for(lambda r: stream_response(body))

    chunks = await collect(adapter, chat(stream=True))

    assert [c.payload["choices"][0]["delta"]["content"] for c in chunks[:2]] == ["Hel", "lo"]
    assert chunks[0].usage is None
    usage = chunks[2].usage
    assert usage is not None
    assert usage.total_tokens == 7


async def test_stream_tolerates_comments_crlf_and_other_fields() -> None:
    body = (
        b": keep-alive\r\n\r\n"
        b"event: message\r\nid: 7\r\ndata: " + json.dumps(chunk("a")).encode() + b"\r\n\r\n"
        b"data: [DONE]\r\n\r\n"
    )
    adapter = adapter_for(lambda r: stream_response(body))

    chunks = await collect(adapter, chat(stream=True))

    assert len(chunks) == 1


async def test_stream_handles_events_split_across_network_reads() -> None:
    raw = sse(chunk("split"), "[DONE]")

    async def pieces() -> AsyncIterator[bytes]:
        for index in range(0, len(raw), 3):
            yield raw[index : index + 3]

    adapter = adapter_for(lambda r: stream_response(pieces()))

    chunks = await collect(adapter, chat(stream=True))

    assert chunks[0].payload["choices"][0]["delta"]["content"] == "split"


async def test_stream_fails_before_the_first_chunk_on_http_errors() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(503, json={"error": "overloaded"}))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.UNAVAILABLE
    assert error.retryable is True


async def test_stream_requires_an_event_stream_content_type() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200, json=COMPLETION))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.INVALID_RESPONSE


async def test_an_error_event_before_any_chunk_is_a_rejection() -> None:
    adapter = adapter_for(lambda r: stream_response(sse({"error": {"message": "bad"}})))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.REJECTED


async def test_an_empty_stream_is_an_invalid_response() -> None:
    adapter = adapter_for(lambda r: stream_response(b""))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.INVALID_RESPONSE


@pytest.mark.parametrize(
    "body",
    [
        sse(chunk("a")),  # clean end, no [DONE]
        sse(chunk("a"), tail=b"data: {broken"),  # a half-written event
        sse(chunk("a"), "{this is not json}"),
        sse(chunk("a"), {"error": {"message": "server fell over"}}),
        sse(chunk("a"), {"no": "choices"}),
    ],
)
async def test_a_stream_that_goes_wrong_after_it_began_is_interrupted(body: bytes) -> None:
    adapter = adapter_for(lambda r: stream_response(body))
    dep = deployment()
    received: list[StreamChunk] = []

    async def drain() -> None:
        async for item in adapter.stream(adapter.prepare_request(chat(stream=True), dep), dep):
            received.append(item)

    with pytest.raises(ProviderError) as info:
        await drain()

    assert len(received) == 1  # the good chunk still arrived
    assert info.value.kind is ProviderErrorKind.INTERRUPTED


async def test_a_connection_drop_mid_stream_is_interrupted() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse(chunk("a"))
        raise httpx2.ReadError("connection lost")

    adapter = adapter_for(lambda r: stream_response(body()))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.INTERRUPTED


async def test_an_idle_timeout_mid_stream_is_interrupted_not_a_timeout() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse(chunk("a"))
        raise httpx2.ReadTimeout("idle")

    adapter = adapter_for(lambda r: stream_response(body()))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.INTERRUPTED


async def test_a_timeout_before_the_first_chunk_is_a_timeout() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("no first byte")

    error = await failure_of(adapter_for(handler), chat(stream=True))

    assert error.kind is ProviderErrorKind.TIMEOUT


async def test_an_oversized_event_is_rejected_not_buffered() -> None:
    adapter = adapter_for(
        lambda r: stream_response(b"data: " + b"x" * 5000 + b"\n\n"), max_event_bytes=1000
    )

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.INVALID_RESPONSE
    assert "exceeded" in error.detail


async def test_invalid_utf8_is_rejected() -> None:
    adapter = adapter_for(lambda r: stream_response(b"data: \xff\xfe\n\n"))

    error = await failure_of(adapter, chat(stream=True))

    assert error.kind is ProviderErrorKind.INVALID_RESPONSE


def test_a_prepared_request_never_shows_headers_in_its_repr() -> None:
    prepared = PreparedRequest(path="/p", body={}, headers={"Authorization": "Bearer top-secret"})

    assert "top-secret" not in repr(prepared)


# --- probing an account (no tokens spent) --------------------------------------------------


async def test_a_probe_lists_the_models_with_the_credential() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"object": "list", "data": []})

    outcome = await adapter_for(handler).probe(deployment(api_key="probe-secret"))

    assert outcome.ok is True
    assert outcome.error_code is None
    assert outcome.latency_ms is not None
    assert outcome.latency_ms >= 0
    (request,) = seen
    assert (request.method, str(request.url)) == ("GET", "http://upstream.test:9000/v1/models")
    assert request.headers["authorization"] == "Bearer probe-secret"


async def test_a_probe_without_a_credential_sends_no_authorization() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"data": []})

    outcome = await adapter_for(handler).probe(deployment(api_key=None))

    assert outcome.ok is True
    assert "authorization" not in seen[0].headers


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "UPSTREAM_REJECTED_CREDENTIAL"),
        (403, "UPSTREAM_REJECTED_CREDENTIAL"),
        (404, "UPSTREAM_PROBE_UNSUPPORTED"),
        (405, "UPSTREAM_PROBE_UNSUPPORTED"),
        (408, "UPSTREAM_UNAVAILABLE"),
        (429, "UPSTREAM_UNAVAILABLE"),
        (500, "UPSTREAM_UNAVAILABLE"),
        (503, "UPSTREAM_UNAVAILABLE"),
        (400, "UPSTREAM_REJECTED"),
        (418, "UPSTREAM_REJECTED"),
    ],
)
async def test_a_probe_answers_in_a_fixed_vocabulary(status: int, code: str) -> None:
    body = b"SENTINEL upstream body that must never be surfaced"

    outcome = await adapter_for(lambda request: httpx2.Response(status, content=body)).probe(
        deployment(api_key="k")
    )

    assert outcome.ok is False
    assert outcome.error_code == code
    assert "SENTINEL" not in repr(outcome)


async def test_a_probe_that_times_out_or_cannot_connect_says_so() -> None:
    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("too slow", request=request)

    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    timed_out = await adapter_for(slow).probe(deployment())
    unreachable = await adapter_for(down).probe(deployment())

    assert (timed_out.ok, timed_out.error_code) == (False, "UPSTREAM_TIMEOUT")
    assert (unreachable.ok, unreachable.error_code) == (False, "UPSTREAM_UNREACHABLE")
    assert timed_out.latency_ms is None
    assert unreachable.latency_ms is None


async def test_a_probe_does_not_follow_redirects_off_the_allowed_host() -> None:
    # the application's client never follows redirects; a 3xx is just a rejection here
    outcome = await adapter_for(
        lambda request: httpx2.Response(302, headers={"location": "http://169.254.169.254/"})
    ).probe(deployment(api_key="k"))

    assert outcome.ok is False
    assert outcome.error_code == "UPSTREAM_REJECTED"
