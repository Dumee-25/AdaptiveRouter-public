from fastapi.testclient import TestClient

from app.main import app
from app.scenarios import FIXED_CONTENT, FIXED_ID

client = TestClient(app)

VALID_REQUEST = {"model": "anything", "messages": [{"role": "user", "content": "hi"}]}


def test_health_endpoints() -> None:
    for path in ("/health/live", "/health/ready"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json() == {"service": "mock-llm", "status": "ok"}


def test_chat_completion_is_valid_and_deterministic() -> None:
    first = client.post("/v1/chat/completions", json=VALID_REQUEST)
    second = client.post(
        "/v1/chat/completions",
        json={"model": "other", "messages": [{"role": "user", "content": "different"}]},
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


def test_invalid_request_gets_openai_style_error_without_echoing_input() -> None:
    sentinel = "do-not-echo-this-prompt"
    response = client.post("/v1/chat/completions", json={"model": "m", "messages": sentinel})

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "messages" in error["message"]
    assert sentinel not in response.text


def test_streaming_is_rejected_for_now() -> None:
    response = client.post("/v1/chat/completions", json={**VALID_REQUEST, "stream": True})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "stream_not_supported"
