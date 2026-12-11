"""Contract tests for the Anthropic Messages adapter, against recorded-shape fixtures.

No network and no real credential: every upstream answer is an
``httpx2.MockTransport`` fixture shaped like the Messages API's documented
responses and stream events.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from app.providers.anthropic import API_VERSION, DEFAULT_MAX_TOKENS, AnthropicAdapter
from app.providers.base import (
    Capabilities,
    ChatRequest,
    Deployment,
    Message,
    ProviderError,
    ProviderErrorKind,
    StreamChunk,
    UnsupportedFeatureError,
    UsageSource,
)
from app.wire import ChatCompletionResponse

pytestmark = pytest.mark.anyio

PLACEHOLDER_KEY = "test-placeholder-not-a-real-key"

MESSAGE: dict[str, Any] = {
    "id": "msg_01",
    "type": "message",
    "role": "assistant",
    "model": "upstream-claude",
    "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": " there"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 12, "output_tokens": 5},
}

ALL = Capabilities(
    chat=True, streaming=True, stream_usage=True, system_messages=True, developer_role=True
)


def deployment(capabilities: Capabilities = ALL, api_key: str | None = None) -> Deployment:
    return Deployment(
        alias="claude",
        provider_type="anthropic",
        base_url="http://anthropic.test",
        model="upstream-claude",
        capabilities=capabilities,
        connect_timeout_seconds=1,
        first_byte_timeout_seconds=2,
        stream_idle_timeout_seconds=2,
        request_deadline_seconds=5,
        api_key=api_key,
    )


def chat(*messages: tuple[str, str], stream: bool = False, **kwargs: Any) -> ChatRequest:
    turns = messages or (("user", "hello"),)
    return ChatRequest(
        messages=tuple(Message(role, content) for role, content in turns),  # type: ignore[arg-type]
        stream=stream,
        **kwargs,
    )


def adapter_for(
    handler: Callable[[httpx2.Request], httpx2.Response], **kwargs: Any
) -> AnthropicAdapter:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return AnthropicAdapter(client, max_response_bytes=kwargs.pop("max_response", 8192), **kwargs)


def event(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


def message_start(input_tokens: int = 12) -> bytes:
    return event(
        "message_start",
        message={
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "model": "upstream-claude",
            "content": [],
            "stop_reason": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": 1},
        },
    )


def text_delta(text: str) -> bytes:
    return event("content_block_delta", index=0, delta={"type": "text_delta", "text": text})


def message_delta(stop_reason: str = "end_turn", output_tokens: int = 5) -> bytes:
    return event(
        "message_delta",
        delta={"stop_reason": stop_reason, "stop_sequence": None},
        usage={"output_tokens": output_tokens},
    )


FULL_STREAM = b"".join(
    [
        message_start(),
        event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        event("ping"),
        text_delta("Hel"),
        text_delta("lo"),
        event("content_block_stop", index=0),
        message_delta(),
        event("message_stop"),
    ]
)


def streaming(body: bytes, status: int = 200) -> Callable[[httpx2.Request], httpx2.Response]:
    return lambda request: httpx2.Response(
        status, headers={"content-type": "text/event-stream"}, content=body
    )


async def collect(adapter: AnthropicAdapter, request: ChatRequest) -> list[StreamChunk]:
    dep = deployment()
    return [c async for c in adapter.stream(adapter.prepare_request(request, dep), dep)]


# --- request mapping ------------------------------------------------------------------


def test_prepare_request_maps_the_supported_fields() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))
    request = chat(
        ("system", "Be brief."),
        ("developer", "Answer in English."),
        ("user", "Hi"),
        ("assistant", "Hello"),
        ("user", "How are you?"),
        max_tokens=50,
        temperature=0.5,
    )

    prepared = adapter.prepare_request(request, deployment(api_key=PLACEHOLDER_KEY))

    assert prepared.path == "/v1/messages"
    assert prepared.body == {
        "model": "upstream-claude",
        "system": "Be brief.\n\nAnswer in English.",
        "messages": [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello"},
            {"role": "user", "content": "How are you?"},
        ],
        "max_tokens": 50,
        "temperature": 0.5,
        "stream": False,
    }
    assert prepared.headers["x-api-key"] == PLACEHOLDER_KEY
    assert prepared.headers["anthropic-version"] == API_VERSION
    assert "Authorization" not in prepared.headers


def test_max_tokens_falls_back_to_the_reservation_bound_then_the_default() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))

    bounded = adapter.prepare_request(chat(output_token_bound=321), deployment())
    unbounded = adapter.prepare_request(chat(), deployment())

    assert bounded.body["max_tokens"] == 321
    assert unbounded.body["max_tokens"] == DEFAULT_MAX_TOKENS


def test_no_credential_no_key_header() -> None:
    prepared = adapter_for(lambda r: httpx2.Response(200)).prepare_request(chat(), deployment())

    assert "x-api-key" not in prepared.headers


@pytest.mark.parametrize(
    ("request_", "feature"),
    [
        (chat(("assistant", "Hi"), ("user", "Hello")), "does not start with a user message"),
        (chat(("user", "Hi"), ("system", "late")), "system messages after the conversation"),
        (chat(("system", "only a system prompt")), "does not start with a user message"),
        (chat(temperature=1.5), "temperature above 1"),
        (chat(temperature=0.5, top_p=0.9), "temperature and top_p together"),
    ],
)
def test_requests_without_a_faithful_mapping_are_refused(
    request_: ChatRequest, feature: str
) -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))

    with pytest.raises(UnsupportedFeatureError) as info:
        adapter.validate_capabilities(request_, deployment())

    assert feature in info.value.feature


def test_undeclared_capabilities_are_refused() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))
    no_system = Capabilities(chat=True, streaming=False)

    with pytest.raises(UnsupportedFeatureError):
        adapter.validate_capabilities(chat(("system", "s"), ("user", "u")), deployment(no_system))
    with pytest.raises(UnsupportedFeatureError):
        adapter.validate_capabilities(chat(stream=True), deployment(no_system))


def test_a_mappable_request_passes() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200))

    adapter.validate_capabilities(
        chat(("system", "s"), ("user", "u"), temperature=1.0, max_tokens=10), deployment()
    )


# --- non-streaming --------------------------------------------------------------------


async def test_complete_translates_the_message_to_a_chat_completion() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=MESSAGE)

    adapter = adapter_for(handler)
    dep = deployment(api_key=PLACEHOLDER_KEY)

    result = await adapter.complete(adapter.prepare_request(chat(max_tokens=20), dep), dep)

    assert str(seen[0].url) == "http://anthropic.test/v1/messages"
    assert seen[0].headers["x-api-key"] == PLACEHOLDER_KEY
    ChatCompletionResponse.model_validate(result.payload)
    assert result.payload["object"] == "chat.completion"
    assert result.payload["choices"] == [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello there"},
            "finish_reason": "stop",
        }
    ]
    assert result.payload["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "total_tokens": 17,
    }
    assert result.usage.source is UsageSource.REPORTED
    assert result.usage.total_tokens == 17


async def test_cache_tokens_count_as_prompt_tokens() -> None:
    message = {
        **MESSAGE,
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 4,
            "cache_read_input_tokens": 6,
            "output_tokens": 5,
        },
    }
    adapter = adapter_for(lambda r: httpx2.Response(200, json=message))
    dep = deployment()

    result = await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert result.usage.prompt_tokens == 20
    assert result.usage.total_tokens == 25


@pytest.mark.parametrize(
    ("stop_reason", "finish_reason"),
    [("end_turn", "stop"), ("stop_sequence", "stop"), ("max_tokens", "length")],
)
async def test_stop_reasons_map_to_finish_reasons(stop_reason: str, finish_reason: str) -> None:
    adapter = adapter_for(
        lambda r: httpx2.Response(200, json={**MESSAGE, "stop_reason": stop_reason})
    )
    dep = deployment()

    result = await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert result.payload["choices"][0]["finish_reason"] == finish_reason


async def test_missing_usage_is_unavailable_not_zero() -> None:
    message = {key: value for key, value in MESSAGE.items() if key != "usage"}
    adapter = adapter_for(lambda r: httpx2.Response(200, json=message))
    dep = deployment()

    result = await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert "usage" not in result.payload
    assert result.usage.source is UsageSource.UNAVAILABLE


@pytest.mark.parametrize(
    ("status", "kind", "retryable"),
    [
        (429, ProviderErrorKind.UNAVAILABLE, True),
        (500, ProviderErrorKind.UNAVAILABLE, True),
        (529, ProviderErrorKind.UNAVAILABLE, True),  # overloaded
        (408, ProviderErrorKind.TIMEOUT, True),
        (400, ProviderErrorKind.REJECTED, False),
        (401, ProviderErrorKind.REJECTED, False),
        (403, ProviderErrorKind.REJECTED, False),
    ],
)
async def test_complete_classifies_http_statuses(
    status: int, kind: ProviderErrorKind, retryable: bool
) -> None:
    adapter = adapter_for(
        lambda r: httpx2.Response(
            status, json={"type": "error", "error": {"message": "secret internal detail"}}
        )
    )
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.kind is kind
    assert info.value.retryable is retryable
    assert info.value.upstream_status == status
    # An error response means nothing was generated, so nothing was used.
    assert info.value.may_have_used_tokens is False
    assert "secret internal detail" not in info.value.detail


async def test_complete_reads_retry_after() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(429, headers={"retry-after": "3"}))
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.retry_after_seconds == 3.0


@pytest.mark.parametrize(
    ("raised", "kind", "may_have_used_tokens"),
    [
        (httpx2.ConnectError("refused"), ProviderErrorKind.UNAVAILABLE, False),
        (httpx2.ConnectTimeout("t"), ProviderErrorKind.TIMEOUT, False),
        (httpx2.ReadTimeout("t"), ProviderErrorKind.TIMEOUT, True),
    ],
)
async def test_complete_classifies_transport_errors(
    raised: Exception, kind: ProviderErrorKind, may_have_used_tokens: bool
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise raised

    adapter = adapter_for(handler)
    dep = deployment()

    with pytest.raises(ProviderError) as info:
        await adapter.complete(adapter.prepare_request(chat(), dep), dep)

    assert info.value.kind is kind
    assert info.value.retryable is True
    assert info.value.may_have_used_tokens is may_have_used_tokens


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps({**MESSAGE, "type": "completion"}).encode(),
        json.dumps({**MESSAGE, "content": "text"}).encode(),
        json.dumps({**MESSAGE, "content": [{"type": "tool_use", "id": "t", "input": {}}]}).encode(),
        json.dumps({**MESSAGE, "content": [{"type": "text"}]}).encode(),
    ],
)
async def test_complete_rejects_anything_that_is_not_a_text_message(body: bytes) -> None:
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


# --- streaming ------------------------------------------------------------------------


async def test_a_stream_is_translated_into_chat_completion_chunks() -> None:
    adapter = adapter_for(streaming(FULL_STREAM))

    chunks = await collect(adapter, chat(stream=True))

    deltas = [c.payload["choices"][0]["delta"] for c in chunks if c.payload["choices"]]
    assert deltas == [{"role": "assistant", "content": "Hel"}, {"content": "lo"}, {}]
    finishes = [c.payload["choices"][0]["finish_reason"] for c in chunks if c.payload["choices"]]
    assert finishes == [None, None, "stop"]
    assert all(c.payload["object"] == "chat.completion.chunk" for c in chunks)
    usage_chunk = chunks[-1]
    assert usage_chunk.payload["choices"] == []
    assert usage_chunk.payload["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "total_tokens": 17,
    }
    assert usage_chunk.usage is not None
    assert usage_chunk.usage.source is UsageSource.REPORTED


async def test_a_stream_with_no_text_still_ends_properly() -> None:
    body = message_start() + message_delta(output_tokens=0) + event("message_stop")
    adapter = adapter_for(streaming(body))

    chunks = await collect(adapter, chat(stream=True))

    assert chunks[0].payload["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert chunks[0].payload["choices"][0]["finish_reason"] == "stop"


async def test_the_stream_request_asks_for_a_stream() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return streaming(FULL_STREAM)(request)

    await collect(adapter_for(handler), chat(stream=True))

    assert json.loads(seen[0].content)["stream"] is True
    assert seen[0].headers["accept"] == "text/event-stream"


async def test_a_stream_fails_before_any_chunk_on_http_errors() -> None:
    adapter = adapter_for(streaming(b"", status=529))

    with pytest.raises(ProviderError) as info:
        await collect(adapter, chat(stream=True))

    assert info.value.kind is ProviderErrorKind.UNAVAILABLE
    assert info.value.retryable is True


@pytest.mark.parametrize(
    ("error_type", "kind", "retryable"),
    [
        ("overloaded_error", ProviderErrorKind.UNAVAILABLE, True),
        ("api_error", ProviderErrorKind.UNAVAILABLE, True),
        ("invalid_request_error", ProviderErrorKind.REJECTED, False),
    ],
)
async def test_an_error_event_before_any_text_fails_before_the_stream_starts(
    error_type: str, kind: ProviderErrorKind, retryable: bool
) -> None:
    # Nothing has been emitted yet, so the gateway can still answer with a JSON error
    # or try another deployment.
    body = message_start() + event("error", error={"type": error_type, "message": "detail"})
    adapter = adapter_for(streaming(body))
    dep = deployment()
    events = adapter.stream(adapter.prepare_request(chat(stream=True), dep), dep)

    with pytest.raises(ProviderError) as info:
        await anext(events)

    assert info.value.kind is kind
    assert info.value.retryable is retryable


@pytest.mark.parametrize(
    "tail",
    [
        event("error", error={"type": "overloaded_error", "message": "x"}),
        b"",  # closed without message_stop
        b"data: {not json\n\n",
        text_delta("x").replace(b"text_delta", b"input_json_delta"),
    ],
)
async def test_a_stream_that_breaks_after_it_began_is_interrupted(tail: bytes) -> None:
    body = message_start() + text_delta("partial") + tail
    adapter = adapter_for(streaming(body))
    dep = deployment()
    events = adapter.stream(adapter.prepare_request(chat(stream=True), dep), dep)

    first = await anext(events)
    assert first.payload["choices"][0]["delta"]["content"] == "partial"
    with pytest.raises(ProviderError) as info:
        async for _ in events:
            pass

    assert info.value.kind is ProviderErrorKind.INTERRUPTED
    assert info.value.retryable is False


async def test_a_stream_that_ends_before_any_text_is_invalid() -> None:
    adapter = adapter_for(streaming(message_start()))

    with pytest.raises(ProviderError) as info:
        await collect(adapter, chat(stream=True))

    assert info.value.kind is ProviderErrorKind.INVALID_RESPONSE


async def test_a_stream_requires_an_event_stream_content_type() -> None:
    adapter = adapter_for(lambda r: httpx2.Response(200, json=MESSAGE))

    with pytest.raises(ProviderError) as info:
        await collect(adapter, chat(stream=True))

    assert info.value.kind is ProviderErrorKind.INVALID_RESPONSE


async def test_unknown_event_types_are_ignored() -> None:
    body = message_start() + event("future_event", data={}) + text_delta("ok")
    body += message_delta() + event("message_stop")
    adapter = adapter_for(streaming(body))

    chunks = await collect(adapter, chat(stream=True))

    assert chunks[0].payload["choices"][0]["delta"]["content"] == "ok"


# --- verification ---------------------------------------------------------------------


async def test_a_probe_lists_models_with_the_key_and_version() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"data": [], "has_more": False})

    outcome = await adapter_for(handler).probe(deployment(api_key=PLACEHOLDER_KEY))

    assert outcome.ok
    assert str(seen[0].url) == "http://anthropic.test/v1/models"
    assert seen[0].method == "GET"
    assert seen[0].headers["x-api-key"] == PLACEHOLDER_KEY
    assert seen[0].headers["anthropic-version"] == API_VERSION


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "UPSTREAM_REJECTED_CREDENTIAL"), (403, "UPSTREAM_REJECTED_CREDENTIAL")],
)
async def test_a_probe_answers_in_a_fixed_vocabulary(status: int, code: str) -> None:
    adapter = adapter_for(lambda r: httpx2.Response(status, json={"error": "secret detail"}))

    outcome = await adapter.probe(deployment(api_key=PLACEHOLDER_KEY))

    assert not outcome.ok
    assert outcome.error_code == code
