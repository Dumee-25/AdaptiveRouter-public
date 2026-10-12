"""The official OpenAI Python SDK, pointed at the gateway.

SPEC.md section 19, Phase 1 gate: "official-style SDK client can use Tenax base
URL". The SDK talks to the real app in-process (ASGI transport), with the
upstream stubbed. ``max_retries=0`` so a failure is seen, not retried.
"""

from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import openai
import pytest

from tests.conftest import (
    DEV_KEY,
    UPSTREAM_COMPLETION,
    USAGE_CHUNK,
    delta_chunk,
    event_stream_response,
    sse_event,
    upstream_ok,
)

pytestmark = pytest.mark.anyio

RunningApp = Callable[..., Any]
MESSAGES: list[Any] = [{"role": "user", "content": "Say hello."}]


async def client_for(
    running_app: RunningApp,
    handler: Callable[[httpx2.Request], httpx2.Response] = upstream_ok,
    api_key: str = DEV_KEY,
) -> openai.AsyncOpenAI:
    app = await running_app(handler)
    transport = httpx2.ASGITransport(app=app)
    return openai.AsyncOpenAI(
        api_key=api_key,
        base_url="http://gw.test/v1",
        http_client=httpx2.AsyncClient(transport=transport),
        max_retries=0,
    )


async def test_chat_completion(running_app: RunningApp) -> None:
    client = await client_for(running_app)

    completion = await client.chat.completions.create(model="tenax/auto", messages=MESSAGES)

    assert completion.choices[0].message.content == "hello from the upstream"
    assert completion.choices[0].finish_reason == "stop"
    assert completion.usage is not None
    assert completion.usage.total_tokens == 7


async def test_task_class_in_the_model_name(running_app: RunningApp) -> None:
    client = await client_for(running_app)

    completion = await client.chat.completions.create(model="tenax/classify", messages=MESSAGES)

    assert completion.id == UPSTREAM_COMPLETION["id"]


async def test_streaming(running_app: RunningApp) -> None:
    async def body() -> AsyncIterator[bytes]:
        for part in ("Hel", "lo", " there"):
            yield sse_event(delta_chunk(part))
        yield sse_event("[DONE]")

    client = await client_for(running_app, lambda request: event_stream_response(body()))

    stream = await client.chat.completions.create(
        model="tenax/auto", messages=MESSAGES, stream=True
    )
    text = "".join([chunk.choices[0].delta.content or "" async for chunk in stream])

    assert text == "Hello there"


async def test_streaming_with_usage(running_app: RunningApp) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("hi"))
        yield sse_event(USAGE_CHUNK)
        yield sse_event("[DONE]")

    client = await client_for(running_app, lambda request: event_stream_response(body()))

    stream = await client.chat.completions.create(
        model="tenax/auto",
        messages=MESSAGES,
        stream=True,
        stream_options={"include_usage": True},
    )
    chunks = [chunk async for chunk in stream]

    assert chunks[-1].usage is not None
    assert chunks[-1].usage.total_tokens == 7


async def test_listing_models(running_app: RunningApp) -> None:
    client = await client_for(running_app)

    models = await client.models.list()

    assert "tenax/auto" in {model.id for model in models.data}


async def test_a_bad_key_raises_authentication_error(running_app: RunningApp) -> None:
    client = await client_for(running_app, api_key="tx_test_" + "z" * 40)

    with pytest.raises(openai.AuthenticationError):
        await client.chat.completions.create(model="tenax/auto", messages=MESSAGES)


async def test_an_unknown_model_raises_not_found(running_app: RunningApp) -> None:
    client = await client_for(running_app)

    with pytest.raises(openai.NotFoundError):
        await client.chat.completions.create(model="gpt-4o", messages=MESSAGES)


async def test_an_unsupported_parameter_raises_bad_request(running_app: RunningApp) -> None:
    client = await client_for(running_app)

    with pytest.raises(openai.BadRequestError) as info:
        await client.chat.completions.create(
            model="tenax/auto",
            messages=MESSAGES,
            tools=[{"type": "function", "function": {"name": "f", "parameters": {}}}],
        )

    assert "tools" in str(info.value)


async def test_an_upstream_outage_raises_a_server_error(running_app: RunningApp) -> None:
    client = await client_for(running_app, lambda request: httpx2.Response(503))

    with pytest.raises(openai.InternalServerError):
        await client.chat.completions.create(model="tenax/auto", messages=MESSAGES)


async def test_a_stream_that_breaks_raises_instead_of_ending_quietly(
    running_app: RunningApp,
) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("par"))
        raise httpx2.ReadError("connection lost")

    client = await client_for(running_app, lambda request: event_stream_response(body()))
    received: list[str] = []

    async def drain() -> None:
        stream = await client.chat.completions.create(
            model="tenax/auto", messages=MESSAGES, stream=True
        )
        async for chunk in stream:
            received.append(chunk.choices[0].delta.content or "")

    with pytest.raises(openai.APIError) as info:
        await drain()

    assert received == ["par"]
    assert "interrupted" in str(info.value).lower()
