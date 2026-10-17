import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import scenarios
from app.main import app, create_app, fingerprint
from app.scenarios import FIXED_CONTENT, FIXED_ID, stream_events
from app.schemas import ChatCompletionRequest
from app.stats import STATS

client = TestClient(app)

MESSAGES = [{"role": "user", "content": "hi"}]


def request_for(model: str, **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": MESSAGES, **extra}


@pytest.fixture(autouse=True)
def fresh_stats() -> None:
    STATS.reset()


def sse_payloads(text: str) -> list[str]:
    """The ``data:`` payload of each event in an SSE body, in order."""
    return [line.removeprefix("data: ") for line in text.split("\n\n") if line.startswith("data: ")]


def test_health_endpoints() -> None:
    for path in ("/health/live", "/health/ready"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json() == {"service": "mock-llm", "status": "ok"}


def test_chat_completion_is_valid_and_deterministic() -> None:
    first = client.post("/v1/chat/completions", json=request_for("mock-llm-1"))
    second = client.post(
        "/v1/chat/completions",
        json={"model": "mock-llm-1", "messages": [{"role": "user", "content": "different"}]},
    )

    assert first.status_code == 200
    body = first.json()
    assert body["id"] == FIXED_ID
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": FIXED_CONTENT}
    assert body["choices"][0]["finish_reason"] == "stop"
    usage = body["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert second.json() == body


def test_streaming_emits_the_content_word_by_word_and_ends_with_done() -> None:
    response = client.post("/v1/chat/completions", json=request_for("mock-llm-1", stream=True))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    payloads = sse_payloads(response.text)
    assert payloads[-1] == "[DONE]"
    chunks = [json.loads(p) for p in payloads[:-1]]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text == FIXED_CONTENT
    assert not any("usage" in c for c in chunks)  # only when asked for


def test_streaming_includes_usage_when_asked() -> None:
    response = client.post(
        "/v1/chat/completions",
        json=request_for("mock-llm-1", stream=True, stream_options={"include_usage": True}),
    )

    chunks = [json.loads(p) for p in sse_payloads(response.text)[:-1]]
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"]["total_tokens"] == 20


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("model", "status", "code"),
    [
        ("mock-error-429", 429, "rate_limit_exceeded"),
        ("mock-error-503", 503, "server_overloaded"),
        ("mock-error-400", 400, "invalid_request"),
    ],
)
def test_error_fixtures_fail_before_any_stream_byte(
    model: str, status: int, code: str, stream: bool
) -> None:
    response = client.post("/v1/chat/completions", json=request_for(model, stream=stream))

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["content-type"].startswith("application/json")


def test_rate_limit_fixture_sends_retry_after() -> None:
    response = client.post("/v1/chat/completions", json=request_for("mock-error-429"))

    assert response.headers["retry-after"] == "1"


def test_slow_fixture_delays_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scenarios, "SLOW_SECONDS", 0.05)

    response = client.post("/v1/chat/completions", json=request_for("mock-slow"))

    assert response.status_code == 200
    assert response.json()["id"] == FIXED_ID


def test_malformed_fixtures() -> None:
    plain = client.post("/v1/chat/completions", json=request_for("mock-malformed"))
    streamed = client.post("/v1/chat/completions", json=request_for("mock-malformed", stream=True))

    assert plain.status_code == 200
    with pytest.raises(json.JSONDecodeError):
        plain.json()
    assert sse_payloads(streamed.text) == ["{this is not json}"]


def test_unknown_model_is_a_404_like_a_real_upstream() -> None:
    response = client.post("/v1/chat/completions", json=request_for("gpt-nonexistent"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


def test_invalid_request_gets_openai_style_error_without_echoing_input() -> None:
    sentinel = "do-not-echo-this-prompt"
    response = client.post(
        "/v1/chat/completions", json={"model": "mock-llm-1", "messages": sentinel}
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "messages" in error["message"]
    assert sentinel not in response.text


async def collect(events: AsyncIterator[bytes]) -> list[bytes]:
    return [event async for event in events]


def stream_request() -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(request_for("mock-stream-interrupt", stream=True))


def test_interrupted_stream_drops_the_connection_after_two_chunks() -> None:
    events: list[bytes] = []

    async def drain() -> None:
        generator = stream_events(
            stream_request(), tokens=scenarios.fixed_tokens(), interrupt_after=2, abort=True
        )
        async for event in generator:
            events.append(event)

    with pytest.raises(ConnectionAbortedError):
        asyncio.run(drain())

    # The role chunk and two content chunks were sent; [DONE] never was.
    assert len(events) == 3
    assert all(b"[DONE]" not in event for event in events)


def test_no_done_stream_ends_cleanly_without_done() -> None:
    generator = stream_events(stream_request(), tokens=scenarios.fixed_tokens(), interrupt_after=2)

    events = asyncio.run(collect(generator))

    assert len(events) == 3
    assert not any(b"[DONE]" in event for event in events)


def test_a_cancelled_stream_is_counted_as_a_disconnect() -> None:
    async def scenario() -> None:
        generator = stream_events(stream_request(), tokens=["tok"] * 50, delay_seconds=0.05)
        task = asyncio.create_task(collect(generator))
        await asyncio.sleep(0.12)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert STATS.stream_disconnects == 1
    assert STATS.streams_started == 1
    assert STATS.streams_completed == 0


def test_stats_endpoint_and_reset() -> None:
    client.post("/v1/chat/completions", json=request_for("mock-llm-1", stream=True))

    stats = client.get("/_mock/stats").json()
    assert stats["requests_total"] == 1
    assert stats["streams_completed"] == 1

    assert client.post("/_mock/reset").json()["requests_total"] == 0


# --- provider-style key checking (MOCK_ACCEPTED_API_KEYS) ------------------------------------


def keyed_client(*keys: str) -> TestClient:
    return TestClient(create_app(accepted_api_keys=keys))


def test_without_configured_keys_any_request_is_accepted() -> None:
    response = client.post("/v1/chat/completions", json=request_for("mock-llm-1"))

    assert response.status_code == 200
    assert client.get("/_mock/credentials").json() == {}  # nothing to tell apart


def test_a_keyed_mock_refuses_a_missing_or_wrong_key_like_a_provider() -> None:
    keyed = keyed_client("good-key")

    missing = keyed.post("/v1/chat/completions", json=request_for("mock-llm-1"))
    wrong = keyed.post(
        "/v1/chat/completions",
        json=request_for("mock-llm-1"),
        headers={"Authorization": "Bearer bad-key"},
    )
    not_bearer = keyed.post(
        "/v1/chat/completions",
        json=request_for("mock-llm-1"),
        headers={"Authorization": "Basic good-key"},
    )

    for response in (missing, wrong, not_bearer):
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_api_key"
    assert STATS.unauthorized_total == 3


def test_a_keyed_mock_serves_an_accepted_key_and_records_only_its_fingerprint() -> None:
    keyed = keyed_client("first-key", "second-key")

    for key in ("first-key", "second-key", "second-key"):
        response = keyed.post(
            "/v1/chat/completions",
            json=request_for("mock-llm-1"),
            headers={"Authorization": f"Bearer {key}"},
        )
        assert response.status_code == 200

    seen = keyed.get("/_mock/credentials").json()
    assert seen == {fingerprint("first-key"): 1, fingerprint("second-key"): 2}
    assert "first-key" not in json.dumps(seen)  # a label, never the key
    assert keyed.get("/_mock/stats").json()["unauthorized_total"] == 0


def test_the_fingerprint_is_stable_and_short() -> None:
    assert fingerprint("k") == fingerprint("k")
    assert fingerprint("k") != fingerprint("l")
    assert len(fingerprint("k")) == 16


def test_models_lists_the_mock_model_and_is_not_a_completion() -> None:
    response = client.get("/v1/models")

    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "mock-llm-1"
    assert STATS.requests_total == 0  # what a provider check calls; not counted as a completion


def test_a_keyed_mock_checks_the_key_on_models_too() -> None:
    keyed = keyed_client("good-key")

    missing = keyed.get("/v1/models")
    wrong = keyed.get("/v1/models", headers={"Authorization": "Bearer bad-key"})
    good = keyed.get("/v1/models", headers={"Authorization": "Bearer good-key"})

    assert (missing.status_code, wrong.status_code, good.status_code) == (401, 401, 200)
    assert STATS.unauthorized_total == 2
    assert keyed.get("/_mock/credentials").json() == {fingerprint("good-key"): 1}
