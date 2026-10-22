import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.providers.base import Capabilities
from tests.conftest import (
    AUTH,
    UPSTREAM_COMPLETION,
    VALID_REQUEST,
    GatewayFactory,
    UpstreamLog,
    catalog_of,
    make_catalog,
    make_deployment,
    upstream_ok,
)

PATH = "/v1/chat/completions"
DOCUMENTED_REQUEST = (
    Path(__file__).resolve().parents[3] / "docs" / "api" / "chat-completions.request.json"
)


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


def post(client: TestClient, body: dict[str, Any] | None = None, **kwargs: Any) -> httpx2.Response:
    headers = {**AUTH, **kwargs.pop("headers", {})}
    return client.post(
        PATH, json=VALID_REQUEST if body is None else body, headers=headers, **kwargs
    )


# --- the happy path ---------------------------------------------------------


def test_forwards_to_the_deployment_and_returns_its_response(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = post(client, {**VALID_REQUEST, "max_tokens": 50, "temperature": 0.2, "top_p": 0.9})

    assert response.status_code == 200
    assert response.json() == UPSTREAM_COMPLETION
    assert response.headers["x-tenax-request-id"].startswith("req_")
    assert len(upstream.requests) == 1
    sent = upstream.requests[0]
    assert (sent.method, sent.url.path) == ("POST", "/v1/chat/completions")
    assert upstream.bodies[0] == {
        "model": "upstream-model",  # the deployment's model, not the client's alias
        "messages": [{"role": "user", "content": "Say hello."}],
        "stream": False,
        "max_tokens": 50,
        "temperature": 0.2,
        "top_p": 0.9,
    }


def test_fields_the_gateway_does_not_model_are_kept(gateway: GatewayFactory) -> None:
    completion = {**UPSTREAM_COMPLETION, "system_fingerprint": "fp_123"}
    client = gateway(lambda _request: httpx2.Response(200, json=completion))

    response = post(client)

    assert response.json()["system_fingerprint"] == "fp_123"


@pytest.mark.parametrize("model", ["tenax/auto", "tenax/classify", "tenax/general", "mock-ok"])
def test_every_alias_form_reaches_a_deployment(gateway: GatewayFactory, model: str) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = post(client, {**VALID_REQUEST, "model": model})

    assert response.status_code == 200
    assert len(upstream.requests) == 1


def test_an_explicit_alias_goes_to_its_own_deployment(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    other = make_deployment("other", model="other-model", base_url="http://other.test")
    client = gateway(upstream, catalog=make_catalog(other))

    response = post(client, {**VALID_REQUEST, "model": "other"})

    assert response.status_code == 200
    assert upstream.requests[0].url.host == "other.test"
    assert upstream.bodies[0]["model"] == "other-model"


def test_the_upstream_credential_is_sent_but_never_returned_or_logged(
    gateway: GatewayFactory, caplog: pytest.LogCaptureFixture
) -> None:
    upstream = UpstreamLog(upstream_ok)
    secured = make_deployment("mock-ok", api_key="up-secret-123")
    client = gateway(upstream, catalog=catalog_of(secured))

    with caplog.at_level(logging.DEBUG):
        response = post(client)

    assert upstream.requests[0].headers["authorization"] == "Bearer up-secret-123"
    assert "up-secret-123" not in response.text
    assert "up-secret-123" not in str(response.headers)
    assert "up-secret-123" not in caplog.text


def test_the_access_log_has_metadata_and_no_content(
    gateway: GatewayFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = gateway()
    prompt = "SENTINEL-PROMPT-TEXT-DO-NOT-LOG"

    with caplog.at_level(logging.INFO, logger="tenax.gateway.access"):
        post(client, {"model": "tenax/classify", "messages": [{"role": "user", "content": prompt}]})

    line = caplog.text
    assert "alias=tenax/classify" in line
    assert "task_class=classify" in line
    assert "outcome=ok" in line
    assert "project_id=" in line
    assert prompt not in line
    assert "hello from the upstream" not in line


# --- request validation -----------------------------------------------------


def test_missing_messages_is_invalid_and_never_reaches_the_upstream(
    gateway: GatewayFactory,
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = post(client, {"model": "tenax/auto"})

    error = assert_error(response, status=400, code="INVALID_REQUEST")
    assert "messages" in error["message"]
    assert upstream.requests == []


def test_validation_errors_never_echo_request_content(gateway: GatewayFactory) -> None:
    sentinel = "SENTINEL-prompt-content"
    client = gateway()

    response = post(
        client,
        {"model": "tenax/auto", "messages": [{"role": sentinel, "content": sentinel}]},
    )

    assert_error(response, status=400, code="INVALID_REQUEST")
    assert sentinel not in response.text


def test_wrongly_typed_values_are_not_coerced(gateway: GatewayFactory) -> None:
    error = assert_error(
        post(gateway(), {**VALID_REQUEST, "temperature": "0.5"}),
        status=400,
        code="INVALID_REQUEST",
    )

    assert "temperature" in error["message"]


def test_malformed_json_body(gateway: GatewayFactory) -> None:
    response = gateway().post(
        PATH, content=b"{not json", headers={**AUTH, "content-type": "application/json"}
    )

    assert_error(response, status=400, code="INVALID_REQUEST")


@pytest.mark.parametrize("field", ["tools", "tool_choice", "response_format", "n", "seed", "stop"])
def test_unsupported_parameters_are_rejected_not_dropped(
    gateway: GatewayFactory, field: str
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = post(client, {**VALID_REQUEST, field: 1})

    error = assert_error(response, status=400, code="UNSUPPORTED_FEATURE")
    assert field in error["message"]
    assert upstream.requests == []


def test_an_unknown_policy_is_a_404_and_costs_nothing(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)

    response = post(gateway(upstream), headers={"x-tenax-policy": "balanced"})

    error = assert_error(response, status=404, code="POLICY_NOT_FOUND")
    assert "balanced" in error["message"]
    assert upstream.requests == []


@pytest.mark.parametrize("value", ["Balanced", "has space", "../x", "x" * 80])
def test_a_malformed_policy_name_is_invalid(gateway: GatewayFactory, value: str) -> None:
    response = post(gateway(), headers={"x-tenax-policy": value})

    error = assert_error(response, status=400, code="INVALID_REQUEST")
    assert value not in error["message"]  # the header value is not echoed


def test_stream_options_without_streaming_is_invalid(gateway: GatewayFactory) -> None:
    body = {**VALID_REQUEST, "stream_options": {"include_usage": True}}

    assert_error(post(gateway(), body), status=400, code="INVALID_REQUEST")


@pytest.mark.parametrize("model", ["gpt-4o", "tenax/extract", "tenax/", ""])
def test_unknown_aliases_are_a_404_and_cost_nothing(gateway: GatewayFactory, model: str) -> None:
    upstream = UpstreamLog(upstream_ok)

    response = post(gateway(upstream), {**VALID_REQUEST, "model": model})

    assert response.status_code in (400, 404)  # "" fails validation before alias lookup
    if model:
        assert_error(response, status=404, code="UNKNOWN_MODEL_ALIAS")
    assert upstream.requests == []


def test_a_task_class_header_that_conflicts_with_the_name_is_rejected(
    gateway: GatewayFactory,
) -> None:
    response = post(
        gateway(),
        {**VALID_REQUEST, "model": "tenax/classify"},
        headers={"x-tenax-task-class": "summarize"},
    )

    assert_error(response, status=400, code="INVALID_REQUEST")


def test_an_unknown_task_class_header_is_rejected_not_defaulted(gateway: GatewayFactory) -> None:
    response = post(gateway(), headers={"x-tenax-task-class": "extract"})

    assert_error(response, status=400, code="INVALID_REQUEST")


# --- capabilities -----------------------------------------------------------


@pytest.mark.parametrize(
    ("capabilities", "body", "feature"),
    [
        (Capabilities(chat=True), {"stream": True}, "streaming"),
        (
            Capabilities(chat=True),
            {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]},
            "system messages",
        ),
        (
            Capabilities(chat=True, system_messages=True),
            {"messages": [{"role": "developer", "content": "d"}]},
            "developer role",
        ),
    ],
)
def test_a_missing_capability_is_refused_before_dispatch(
    gateway: GatewayFactory, capabilities: Capabilities, body: dict[str, Any], feature: str
) -> None:
    upstream = UpstreamLog(upstream_ok)
    limited = make_deployment("limited", capabilities=capabilities)
    client = gateway(upstream, catalog=make_catalog(limited))

    response = post(client, {**VALID_REQUEST, "model": "limited", **body})

    error = assert_error(response, status=400, code="UNSUPPORTED_FEATURE")
    assert feature in error["message"]
    assert upstream.requests == []


# --- upstream failures ------------------------------------------------------


def test_an_upstream_timeout_is_a_504(gateway: GatewayFactory) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    response = post(gateway(handler))

    assert_error(response, status=504, code="UPSTREAM_TIMEOUT", retryable=True)


def test_an_unreachable_upstream_is_a_503(gateway: GatewayFactory) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    response = post(gateway(handler))

    assert_error(response, status=503, code="UPSTREAM_UNAVAILABLE", retryable=True)


@pytest.mark.parametrize("upstream_status", [500, 502, 503])
def test_an_upstream_failure_is_a_503(gateway: GatewayFactory, upstream_status: int) -> None:
    client = gateway(lambda _request: httpx2.Response(upstream_status, text="busy"))

    assert_error(post(client), status=503, code="UPSTREAM_UNAVAILABLE", retryable=True)


def test_an_upstream_rate_limit_passes_retry_after_on(gateway: GatewayFactory) -> None:
    client = gateway(lambda _request: httpx2.Response(429, headers={"Retry-After": "7"}))

    response = post(client)

    assert_error(response, status=503, code="UPSTREAM_UNAVAILABLE", retryable=True)
    assert response.headers["retry-after"] == "7"


def test_an_upstream_rejection_is_a_502_that_leaks_nothing(gateway: GatewayFactory) -> None:
    leak = "internal-host.corp key=sk-live-abc123"
    client = gateway(lambda _request: httpx2.Response(400, json={"error": {"message": leak}}))

    response = post(client)

    assert_error(response, status=502, code="UPSTREAM_REJECTED")
    assert "sk-live" not in response.text
    assert "internal-host" not in response.text
    assert "upstream.test" not in response.text


@pytest.mark.parametrize(
    "upstream_body",
    [b"not json at all", b'{"id": "x", "object": "chat.completion"}', b'{"choices": []}'],
)
def test_an_invalid_upstream_body_is_a_502(gateway: GatewayFactory, upstream_body: bytes) -> None:
    client = gateway(lambda _request: httpx2.Response(200, content=upstream_body))

    assert_error(post(client), status=502, code="UPSTREAM_REJECTED")


def test_the_request_deadline_bounds_a_slow_upstream(gateway: GatewayFactory) -> None:
    async def slow(request: httpx2.Request) -> httpx2.Response:
        # Async on purpose: a blocking sleep would stall the event loop, and no
        # timeout can interrupt that.
        await asyncio.sleep(0.5)
        return httpx2.Response(200, json=UPSTREAM_COMPLETION)

    impatient = make_deployment(
        "mock-ok", first_byte_timeout_seconds=0.04, request_deadline_seconds=0.05
    )
    client = gateway(slow, catalog=catalog_of(impatient))

    started = time.monotonic()
    response = post(client)

    assert_error(response, status=504, code="UPSTREAM_TIMEOUT", retryable=True)
    assert time.monotonic() - started < 0.45


def test_an_unexpected_error_is_an_internal_error_without_detail(
    gateway: GatewayFactory,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise RuntimeError("password=hunter2")

    response = post(gateway(handler))

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "hunter2" not in response.text


def test_the_response_body_is_valid_json_for_the_documented_request(
    gateway: GatewayFactory,
) -> None:
    request = json.loads(DOCUMENTED_REQUEST.read_text(encoding="utf-8"))

    response = post(gateway(), request)

    assert response.status_code == 200
    assert response.json()["object"] == "chat.completion"
