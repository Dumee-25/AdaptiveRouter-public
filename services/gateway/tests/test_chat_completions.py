import json
from typing import Any

import httpx2
import pytest

from tests.conftest import (
    UPSTREAM_COMPLETION,
    VALID_REQUEST,
    GatewayFactory,
    UpstreamLog,
    upstream_ok,
)

PATH = "/v1/chat/completions"


def assert_error(
    response: httpx2.Response, *, status: int, code: str, retryable: bool = False
) -> dict[str, Any]:
    assert response.status_code == status
    error: dict[str, Any] = response.json()["error"]
    assert error["code"] == code
    assert error["retryable"] is retryable
    assert error["request_id"].startswith("req_")
    assert response.headers["x-tenax-request-id"] == error["request_id"]
    return error


def test_forwards_to_upstream_and_returns_its_response(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(
        PATH,
        json={**VALID_REQUEST, "max_tokens": 50, "temperature": 0.2, "top_p": 0.9},
    )

    assert response.status_code == 200
    assert response.json() == UPSTREAM_COMPLETION
    assert response.headers["x-tenax-request-id"].startswith("req_")

    # It really called the upstream, with the alias replaced by the configured model.
    assert len(upstream.requests) == 1
    sent = upstream.requests[0]
    assert sent.method == "POST"
    assert sent.url.path == "/v1/chat/completions"
    assert json.loads(sent.content) == {
        "model": "mock-llm-1",
        "messages": [{"role": "user", "content": "Say hello."}],
        "max_tokens": 50,
        "temperature": 0.2,
        "top_p": 0.9,
        "stream": False,
    }


def test_upstream_fields_the_gateway_does_not_model_are_kept(gateway: GatewayFactory) -> None:
    completion = {**UPSTREAM_COMPLETION, "system_fingerprint": "fp_123"}
    client = gateway(lambda _request: httpx2.Response(200, json=completion))

    response = client.post(PATH, json=VALID_REQUEST)

    assert response.status_code == 200
    assert response.json()["system_fingerprint"] == "fp_123"


def test_missing_messages_is_invalid_request(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(PATH, json={"model": "tenax/auto"})

    error = assert_error(response, status=400, code="INVALID_REQUEST")
    assert "messages" in error["message"]
    assert upstream.requests == []


def test_validation_errors_never_echo_request_content(gateway: GatewayFactory) -> None:
    sentinel = "SENTINEL-prompt-content"
    client = gateway(upstream_ok)

    response = client.post(
        PATH,
        json={"model": "tenax/auto", "messages": [{"role": sentinel, "content": sentinel}]},
    )

    assert_error(response, status=400, code="INVALID_REQUEST")
    assert sentinel not in response.text


def test_wrongly_typed_values_are_not_coerced(gateway: GatewayFactory) -> None:
    client = gateway(upstream_ok)

    response = client.post(PATH, json={**VALID_REQUEST, "temperature": "0.5"})

    error = assert_error(response, status=400, code="INVALID_REQUEST")
    assert "temperature" in error["message"]


def test_malformed_json_body(gateway: GatewayFactory) -> None:
    client = gateway(upstream_ok)

    response = client.post(PATH, content=b"{not json", headers={"content-type": "application/json"})

    assert_error(response, status=400, code="INVALID_REQUEST")


@pytest.mark.parametrize("field", ["tools", "tool_choice", "response_format", "n", "seed"])
def test_unsupported_parameters_are_rejected_not_dropped(
    gateway: GatewayFactory, field: str
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(PATH, json={**VALID_REQUEST, field: 1})

    error = assert_error(response, status=400, code="UNSUPPORTED_FEATURE")
    assert field in error["message"]
    assert upstream.requests == []


def test_streaming_is_rejected_explicitly(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(PATH, json={**VALID_REQUEST, "stream": True})

    assert_error(response, status=400, code="UNSUPPORTED_FEATURE")
    assert upstream.requests == []


@pytest.mark.parametrize("header", ["x-tenax-task-class", "x-tenax-policy"])
def test_headers_that_need_project_config_are_rejected(
    gateway: GatewayFactory, header: str
) -> None:
    client = gateway(upstream_ok)

    response = client.post(PATH, json=VALID_REQUEST, headers={header: "balanced"})

    assert_error(response, status=400, code="UNSUPPORTED_FEATURE")


@pytest.mark.parametrize("model", ["gpt-4o", "tenax/classify", "tenax/"])
def test_only_the_auto_alias_is_known(gateway: GatewayFactory, model: str) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(PATH, json={**VALID_REQUEST, "model": model})

    assert_error(response, status=404, code="UNKNOWN_MODEL_ALIAS")
    assert upstream.requests == []


def test_upstream_timeout_maps_to_504(gateway: GatewayFactory) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    response = gateway(handler).post(PATH, json=VALID_REQUEST)

    assert_error(response, status=504, code="UPSTREAM_TIMEOUT", retryable=True)


def test_unreachable_upstream_maps_to_503(gateway: GatewayFactory) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    response = gateway(handler).post(PATH, json=VALID_REQUEST)

    assert_error(response, status=503, code="UPSTREAM_UNAVAILABLE", retryable=True)


@pytest.mark.parametrize("upstream_status", [429, 500, 503])
def test_upstream_overload_or_failure_maps_to_503(
    gateway: GatewayFactory, upstream_status: int
) -> None:
    client = gateway(lambda _request: httpx2.Response(upstream_status, text="busy"))

    response = client.post(PATH, json=VALID_REQUEST)

    assert_error(response, status=503, code="UPSTREAM_UNAVAILABLE", retryable=True)


def test_upstream_rejection_maps_to_502_without_leaking_its_body(
    gateway: GatewayFactory,
) -> None:
    leak = "internal-host.corp key=sk-live-abc123"
    client = gateway(lambda _request: httpx2.Response(400, json={"error": {"message": leak}}))

    response = client.post(PATH, json=VALID_REQUEST)

    assert_error(response, status=502, code="UPSTREAM_REJECTED")
    assert "sk-live" not in response.text
    assert "internal-host" not in response.text


@pytest.mark.parametrize(
    "upstream_body",
    [b"not json at all", b'{"id": "x", "object": "chat.completion"}', b'{"choices": []}'],
)
def test_invalid_upstream_response_maps_to_502(
    gateway: GatewayFactory, upstream_body: bytes
) -> None:
    client = gateway(lambda _request: httpx2.Response(200, content=upstream_body))

    response = client.post(PATH, json=VALID_REQUEST)

    assert_error(response, status=502, code="UPSTREAM_REJECTED")


def test_unexpected_errors_are_internal_errors_without_detail(gateway: GatewayFactory) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise RuntimeError("password=hunter2")

    response = gateway(handler).post(PATH, json=VALID_REQUEST)

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "hunter2" not in response.text


def test_pass_through_is_not_mounted_outside_development(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, app_env="production")

    response = client.post(PATH, json=VALID_REQUEST)

    assert response.status_code == 404
    assert upstream.requests == []
