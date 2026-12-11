"""The Anthropic Messages-shaped endpoint."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app, create_app
from app.scenarios import FIXED_CONTENT
from app.stats import STATS

client = TestClient(app)

HEADERS = {"anthropic-version": "2023-06-01"}
PLACEHOLDER = "test-placeholder-anthropic-key"


def body(model: str = "mock-llm-1", **extra: Any) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }


@pytest.fixture(autouse=True)
def fresh_stats() -> None:
    STATS.reset()


def events(text: str) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines and "data" in lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_a_message_is_valid_and_deterministic() -> None:
    response = client.post("/v1/messages", json=body(), headers=HEADERS)

    assert response.status_code == 200
    message = response.json()
    assert message["type"] == "message"
    assert message["content"] == [{"type": "text", "text": FIXED_CONTENT}]
    assert message["stop_reason"] == "end_turn"
    assert message["usage"] == {"input_tokens": 12, "output_tokens": 8}
    assert STATS.requests_total == 1


def test_a_stream_sends_the_documented_event_sequence() -> None:
    response = client.post("/v1/messages", json=body(stream=True), headers=HEADERS)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    received = events(response.text)
    kinds = [kind for kind, _ in received]
    assert kinds[:3] == ["message_start", "content_block_start", "ping"]
    assert kinds[-3:] == ["content_block_stop", "message_delta", "message_stop"]
    text = "".join(
        data["delta"]["text"] for kind, data in received if kind == "content_block_delta"
    )
    assert text == FIXED_CONTENT
    assert all(data["type"] == kind for kind, data in received)
    assert STATS.streams_completed == 1


@pytest.mark.parametrize(
    ("model", "status", "kind"),
    [
        ("mock-error-429", 429, "rate_limit_error"),
        ("mock-error-503", 503, "api_error"),
        ("mock-overloaded", 529, "overloaded_error"),
        ("mock-error-400", 400, "invalid_request_error"),
    ],
)
def test_error_fixtures_use_the_messages_error_shape(model: str, status: int, kind: str) -> None:
    for stream in (False, True):
        response = client.post("/v1/messages", json=body(model, stream=stream), headers=HEADERS)

        assert response.status_code == status
        assert response.json()["type"] == "error"
        assert response.json()["error"]["type"] == kind


def test_rate_limit_sends_retry_after() -> None:
    response = client.post("/v1/messages", json=body("mock-error-429"), headers=HEADERS)

    assert response.headers["retry-after"] == "1"


def test_a_stream_error_event_comes_before_any_text() -> None:
    response = client.post(
        "/v1/messages", json=body("mock-stream-error", stream=True), headers=HEADERS
    )

    kinds = [kind for kind, _ in events(response.text)]
    assert kinds == ["message_start", "error"]


def test_the_version_header_is_required() -> None:
    response = client.post("/v1/messages", json=body())

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_max_tokens_is_required() -> None:
    request = body()
    del request["max_tokens"]

    response = client.post("/v1/messages", json=request, headers=HEADERS)

    assert response.status_code == 400


def test_an_unknown_model_is_a_404() -> None:
    response = client.post("/v1/messages", json=body("no-such-model"), headers=HEADERS)

    assert response.status_code == 404


def test_a_keyed_mock_checks_x_api_key() -> None:
    keyed = TestClient(create_app([PLACEHOLDER]))

    missing = keyed.post("/v1/messages", json=body(), headers=HEADERS)
    bearer = keyed.post(
        "/v1/messages",
        json=body(),
        headers={**HEADERS, "Authorization": f"Bearer {PLACEHOLDER}"},
    )
    accepted = keyed.post(
        "/v1/messages", json=body(), headers={**HEADERS, "x-api-key": PLACEHOLDER}
    )

    assert missing.status_code == 401
    assert missing.json()["error"]["type"] == "authentication_error"
    assert bearer.status_code == 401  # this dialect's credential is x-api-key
    assert accepted.status_code == 200


def test_models_accepts_either_credential_header() -> None:
    keyed = TestClient(create_app([PLACEHOLDER]))

    with_key = keyed.get("/v1/models", headers={"x-api-key": PLACEHOLDER})
    with_bearer = keyed.get("/v1/models", headers={"Authorization": f"Bearer {PLACEHOLDER}"})
    wrong = keyed.get("/v1/models", headers={"x-api-key": "wrong"})

    assert (with_key.status_code, with_bearer.status_code, wrong.status_code) == (200, 200, 401)
