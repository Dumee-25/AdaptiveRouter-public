"""The client the control API uses to ask the gateway whether a provider account works."""

import json
import uuid
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.connect import ProbeUnavailable, UnconfiguredProber
from app.gateway_prober import PROBE_PATH, GatewayProber
from app.main import create_app
from tests.conftest import make_settings

TOKEN = "internal-token-0123456789-abcdefghij-XYZ"
ORG = uuid.UUID(int=0xA0)
ACCOUNT = uuid.UUID(int=0xAC)


def prober_with(handler: Any) -> GatewayProber:
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    return GatewayProber("http://gateway.test:8080/", TOKEN, client=client)


def probe(prober: GatewayProber) -> Any:
    return prober.probe(org_id=ORG, provider_account_id=ACCOUNT)


def test_the_request_names_the_account_and_carries_the_token() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"ok": True, "latency_ms": 42, "error_code": None})

    result = probe(prober_with(handler))

    assert (result.ok, result.latency_ms, result.error_code) == (True, 42, None)
    (request,) = seen
    assert str(request.url) == f"http://gateway.test:8080{PROBE_PATH}"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "org_id": str(ORG),
        "provider_account_id": str(ACCOUNT),
    }


def test_a_failed_verdict_keeps_its_code_and_latency() -> None:
    result = probe(
        prober_with(
            lambda request: httpx2.Response(
                200,
                json={"ok": False, "latency_ms": 7, "error_code": "UPSTREAM_REJECTED_CREDENTIAL"},
            )
        )
    )

    assert (result.ok, result.latency_ms, result.error_code) == (
        False,
        7,
        "UPSTREAM_REJECTED_CREDENTIAL",
    )


@pytest.mark.parametrize(
    "code", ["a free-form sentence from somewhere", "x" * 200, "lower_case", "", None, 7, ["A"]]
)
def test_an_error_code_that_does_not_look_like_one_is_replaced(code: object) -> None:
    result = probe(
        prober_with(lambda request: httpx2.Response(200, json={"ok": False, "error_code": code}))
    )

    assert result.ok is False
    assert result.error_code == "UPSTREAM_ERROR"


def test_a_nonsense_latency_is_dropped() -> None:
    result = probe(
        prober_with(lambda request: httpx2.Response(200, json={"ok": True, "latency_ms": "fast"}))
    )

    assert result.ok is True
    assert result.latency_ms is None


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(401, json={"error": {"code": "UNAUTHORIZED"}}),
        httpx2.Response(404),
        httpx2.Response(500, text="boom"),
        httpx2.Response(200, text="not json"),
        httpx2.Response(200, json=["ok"]),
        httpx2.Response(200, json={"verdict": "fine"}),
        httpx2.Response(200, json={"ok": "yes"}),
        httpx2.Response(200, json={"ok": 1}),
    ],
)
def test_anything_but_a_clear_verdict_is_unavailable_not_a_failure_of_the_account(
    response: httpx2.Response,
) -> None:
    with pytest.raises(ProbeUnavailable):
        probe(prober_with(lambda request: response))


def test_a_gateway_that_does_not_answer_is_unavailable() -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("late", request=request)

    for handler in (down, slow):
        with pytest.raises(ProbeUnavailable):
            probe(prober_with(handler))


def test_the_token_never_appears_in_what_is_raised() -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot reach with {TOKEN}", request=request)

    with pytest.raises(ProbeUnavailable) as caught:
        probe(prober_with(down))

    assert TOKEN not in str(caught.value)


def test_redirects_are_never_followed() -> None:
    hops: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        hops.append(str(request.url))
        return httpx2.Response(302, headers={"location": "http://elsewhere.test/steal"})

    prober = GatewayProber(
        "http://gateway.test:8080",
        TOKEN,
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )

    # The injected client in this test is configured by the test; the production one is built
    # with follow_redirects=False, which is what keeps the token on its way to the gateway only.
    with pytest.raises(ProbeUnavailable):
        probe(prober)
    assert hops == ["http://gateway.test:8080/internal/v1/probe"]
    assert GatewayProber("http://g.test", TOKEN)._client.follow_redirects is False


# --- wiring ------------------------------------------------------------------------------------


def test_the_application_uses_the_gateway_when_it_is_configured(
    engine: Engine, database_url: str
) -> None:
    settings = make_settings(
        database_url, gateway_internal_url="http://gateway:8080", internal_api_token=TOKEN
    )

    with TestClient(create_app(settings, engine=engine)) as client:
        assert isinstance(client.app.state.prober, GatewayProber)  # type: ignore[attr-defined]


def test_without_a_gateway_verification_is_reported_unavailable(
    engine: Engine, database_url: str
) -> None:
    with TestClient(create_app(make_settings(database_url), engine=engine)) as client:
        assert isinstance(client.app.state.prober, UnconfiguredProber)  # type: ignore[attr-defined]


def test_a_url_without_a_token_does_not_half_configure_it(
    engine: Engine, database_url: str
) -> None:
    settings = make_settings(database_url, gateway_internal_url="http://gateway:8080")

    with TestClient(create_app(settings, engine=engine)) as client:
        assert isinstance(client.app.state.prober, UnconfiguredProber)  # type: ignore[attr-defined]
