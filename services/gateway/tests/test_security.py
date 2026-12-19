"""Security regressions for the public port (SPEC.md 13.5, 18; docs/operations/threat-model.md).

Each test names a way the gateway could leak or be steered, and checks it does not:
no browser can read a response across origins, nothing a caller or an upstream sends
is reflected into a log or an error, and a caller cannot name an address to call.
"""

import logging
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from tests.conftest import AUTH, VALID_REQUEST, GatewayFactory, UpstreamLog, upstream_ok

PATH = "/v1/chat/completions"
WRONG_KEY = "tx_live_SENTINEL-a-key-someone-guessed-0000000000000000"
PROMPT = "SENTINEL-prompt-the-gateway-must-never-log"
UPSTREAM_SECRET_BODY = "SENTINEL-upstream-error-body-with-internal-detail"


def post(client: TestClient, body: dict[str, Any], **headers: str) -> httpx2.Response:
    return client.post(PATH, json=body, headers={**AUTH, **headers})


@pytest.mark.parametrize("path", [PATH, "/v1/models", "/health/ready"])
def test_no_browser_can_read_a_response_across_origins(gateway: GatewayFactory, path: str) -> None:
    client = gateway()
    preflight = client.options(
        path,
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type",
        },
    )
    assert "access-control-allow-origin" not in preflight.headers
    assert "access-control-allow-credentials" not in preflight.headers

    response = client.post(PATH, json=VALID_REQUEST, headers={**AUTH, "Origin": "https://x.test"})
    assert "access-control-allow-origin" not in response.headers


def test_a_rejected_key_is_neither_logged_nor_echoed(
    gateway: GatewayFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = gateway()

    with caplog.at_level(logging.DEBUG):
        response = client.post(
            PATH, json=VALID_REQUEST, headers={"Authorization": f"Bearer {WRONG_KEY}"}
        )

    assert response.status_code == 401
    assert "SENTINEL" not in response.text
    assert "SENTINEL" not in caplog.text


def test_an_upstream_error_body_and_the_prompt_stay_out_of_errors_and_logs(
    gateway: GatewayFactory, caplog: pytest.LogCaptureFixture
) -> None:
    def failing(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": {"message": UPSTREAM_SECRET_BODY}})

    client = gateway(failing)
    body = {**VALID_REQUEST, "messages": [{"role": "user", "content": PROMPT}]}

    with caplog.at_level(logging.DEBUG):
        response = post(client, body)

    assert response.status_code >= 400
    assert response.json()["error"]["code"]
    for text in (response.text, caplog.text):
        assert UPSTREAM_SECRET_BODY not in text
        assert PROMPT not in text
    assert "upstream.test" not in response.text  # no upstream URL in an error


@pytest.mark.parametrize(
    "model",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:5432",
        "upstream.test",
        "../internal/v1/probe",
        "tenax/../../internal",
    ],
)
def test_a_caller_cannot_name_an_address_as_a_model(gateway: GatewayFactory, model: str) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = post(client, {**VALID_REQUEST, "model": model})

    assert response.status_code in (400, 404)
    assert upstream.requests == []
    assert model not in response.text


@pytest.mark.parametrize(
    "header",
    ["x-tenax-base-url", "x-forwarded-host", "host"],
)
def test_request_headers_do_not_steer_where_the_gateway_calls(
    gateway: GatewayFactory, header: str
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = post(client, VALID_REQUEST, **{header: "evil.example"})

    assert response.status_code == 200
    assert [request.url.host for request in upstream.requests] == ["upstream.test"]


def test_the_callers_authorization_never_reaches_the_upstream(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    post(client, VALID_REQUEST, Cookie="session=SENTINEL", **{"x-api-key": "SENTINEL"})

    sent = upstream.requests[0].headers
    assert AUTH["Authorization"] not in str(sent.raw)
    assert "SENTINEL" not in str(sent.raw)
