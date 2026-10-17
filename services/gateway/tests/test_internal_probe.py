"""POST /internal/v1/probe: how the control plane asks "does this provider account work?".

Only the gateway can open a credential, so verification has to happen here. The
properties that matter: the route does not exist without a token, nothing but the
token opens it, the credential is opened only for the account that owns it, the
operator's host allowlist still applies, and the answer is a verdict in a fixed
vocabulary that never carries anything from the provider.
"""

import logging
import uuid
from typing import Any

import httpx2
import pytest
from pydantic import ValidationError
from tenax_security.vault import CredentialSealer, credential_context

from app.routing.accounts import AccountRecord
from app.settings import Settings
from tests.conftest import (
    FakeAccountStore,
    GatewayFactory,
    UpstreamLog,
)

TOKEN = "internal-token-0123456789-abcdefghij-XYZ"
PROBE = "/internal/v1/probe"
ORG = uuid.UUID(int=0xA0)
OTHER_ORG = uuid.UUID(int=0xB0)
ACCOUNT = uuid.UUID(int=0xAC)
SECRET = "sk-live-SENTINEL-provider-secret-0002"


def models_ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json={"object": "list", "data": []})


def account(
    sealer: CredentialSealer | None = None, *, secret: str | None = SECRET, **overrides: Any
) -> AccountRecord:
    sealed = None
    if sealer is not None and secret is not None:
        sealed = sealer.seal(secret, context=credential_context(ORG, ACCOUNT))
    values: dict[str, Any] = {
        "org_id": ORG,
        "provider_account_id": ACCOUNT,
        "provider_type": "openai_compatible",
        "base_url": "http://upstream.test",
        "status": "pending",
        "sealed_credential": sealed,
    }
    return AccountRecord(**{**values, **overrides})


def authed(extra: dict[str, str] | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}", **(extra or {})}


def body(org: uuid.UUID = ORG, account_id: uuid.UUID = ACCOUNT) -> dict[str, str]:
    return {"org_id": str(org), "provider_account_id": str(account_id)}


def configured(gateway: GatewayFactory, handler: Any, *accounts: AccountRecord) -> Any:
    return gateway(
        handler,
        accounts=FakeAccountStore(*accounts),
        internal_api_token=TOKEN,
        upstream_allowed_hosts="upstream.test",
    )


# --- who may call it -------------------------------------------------------------------------


def test_without_a_token_the_route_does_not_exist(gateway: GatewayFactory) -> None:
    client = gateway(models_ok, accounts=FakeAccountStore(account()))

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.status_code == 404


def test_the_token_is_required_and_compared_exactly(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    upstream = UpstreamLog(models_ok)
    client = configured(gateway, upstream, account(sealer))

    for headers in (
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": f"Bearer {TOKEN[:-1]}"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
    ):
        response = client.post(PROBE, json=body(), headers=headers)
        assert response.status_code == 401, headers
        assert response.json()["error"]["code"] == "UNAUTHORIZED"
        assert response.headers["www-authenticate"] == "Bearer"
    assert upstream.requests == []  # nothing was tried on behalf of an unauthenticated caller


def test_a_virtual_api_key_is_not_a_token(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    client = configured(gateway, models_ok, account(sealer))

    response = client.post(
        PROBE, json=body(), headers={"Authorization": "Bearer tx_test_" + "a" * 43}
    )

    assert response.status_code == 401


def test_the_route_is_not_in_the_public_openapi_document(gateway: GatewayFactory) -> None:
    client = gateway(models_ok, internal_api_token=TOKEN)

    schema = client.get("/openapi.json").json()

    assert not any(path.startswith("/internal") for path in schema["paths"])


def test_a_token_that_is_too_short_is_refused_at_startup() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(internal_api_token="short-secret-value")

    assert "short-secret-value" not in str(caught.value)  # a rejected secret is not echoed


# --- the verdicts ---------------------------------------------------------------------------


def test_a_working_account_is_ok_and_the_credential_reached_the_provider(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    upstream = UpstreamLog(models_ok)
    client = configured(gateway, upstream, account(sealer))

    with caplog.at_level(logging.DEBUG):
        response = client.post(PROBE, json=body(), headers=authed())

    assert response.status_code == 200
    verdict = response.json()
    assert verdict["ok"] is True
    assert verdict["error_code"] is None
    assert isinstance(verdict["latency_ms"], int)
    (request,) = upstream.requests
    assert (request.method, request.url.path) == ("GET", "/v1/models")
    assert request.headers["authorization"] == f"Bearer {SECRET}"
    assert SECRET not in response.text
    assert SECRET not in caplog.text


def test_an_account_without_a_credential_is_probed_without_one(
    gateway: GatewayFactory,
) -> None:
    upstream = UpstreamLog(models_ok)  # a local model that needs no key
    client = configured(gateway, upstream, account(None))

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.json()["ok"] is True
    assert "authorization" not in upstream.requests[0].headers


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "UPSTREAM_REJECTED_CREDENTIAL"),
        (403, "UPSTREAM_REJECTED_CREDENTIAL"),
        (404, "UPSTREAM_PROBE_UNSUPPORTED"),
        (503, "UPSTREAM_UNAVAILABLE"),
    ],
)
def test_what_the_provider_says_becomes_a_fixed_code_never_its_body(
    gateway: GatewayFactory, sealer: CredentialSealer, status: int, code: str
) -> None:
    leak = b'{"error": "SENTINEL provider message with the key sk-live-SENTINEL"}'
    client = configured(
        gateway, lambda request: httpx2.Response(status, content=leak), account(sealer)
    )

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.status_code == 200  # the verdict is the answer, not an error
    assert response.json() == {
        "ok": False,
        "latency_ms": response.json()["latency_ms"],
        "error_code": code,
    }
    assert "SENTINEL" not in response.text


def test_an_unreachable_or_slow_provider_is_reported(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("late", request=request)

    unreachable = configured(gateway, down, account(sealer)).post(
        PROBE, json=body(), headers=authed()
    )
    timed_out = configured(gateway, slow, account(sealer)).post(
        PROBE, json=body(), headers=authed()
    )

    assert unreachable.json()["error_code"] == "UPSTREAM_UNREACHABLE"
    assert timed_out.json()["error_code"] == "UPSTREAM_TIMEOUT"


# --- tenant and egress protection -----------------------------------------------------------


def test_an_account_of_another_organization_is_not_found(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    upstream = UpstreamLog(models_ok)
    client = configured(gateway, upstream, account(sealer))

    response = client.post(PROBE, json=body(org=OTHER_ORG), headers=authed())

    assert response.json() == {"ok": False, "latency_ms": None, "error_code": "ACCOUNT_NOT_FOUND"}
    assert upstream.requests == []


def test_an_unknown_account_is_not_found(gateway: GatewayFactory) -> None:
    client = configured(gateway, models_ok)

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.json()["error_code"] == "ACCOUNT_NOT_FOUND"


def test_a_host_the_operator_has_not_approved_is_never_called(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    upstream = UpstreamLog(models_ok)
    client = configured(
        gateway, upstream, account(sealer, base_url="http://internal-admin.corp.test")
    )

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.json()["error_code"] == "ENDPOINT_NOT_ALLOWED"
    assert upstream.requests == []


@pytest.mark.parametrize(
    "url", ["http://169.254.169.254/latest", "http://user:pw@upstream.test", "ftp://upstream.test"]
)
def test_dangerous_endpoints_are_refused_even_if_stored(
    gateway: GatewayFactory, sealer: CredentialSealer, url: str
) -> None:
    upstream = UpstreamLog(models_ok)
    client = configured(gateway, upstream, account(sealer, base_url=url))

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.json()["error_code"] == "ENDPOINT_NOT_ALLOWED"
    assert upstream.requests == []


def test_https_can_be_required(gateway: GatewayFactory, sealer: CredentialSealer) -> None:
    upstream = UpstreamLog(models_ok)
    client = gateway(
        upstream,
        accounts=FakeAccountStore(account(sealer)),
        internal_api_token=TOKEN,
        upstream_allowed_hosts="upstream.test",
        upstream_require_https=True,
    )

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.json()["error_code"] == "ENDPOINT_NOT_ALLOWED"
    assert upstream.requests == []


def test_a_credential_sealed_for_another_account_is_not_opened(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    # A blob copied from some other organization's account row.
    foreign = sealer.seal(SECRET, context=credential_context(OTHER_ORG, uuid.uuid4()))
    upstream = UpstreamLog(models_ok)
    client = configured(gateway, upstream, account(None, sealed_credential=foreign))

    with caplog.at_level(logging.DEBUG):
        response = client.post(PROBE, json=body(), headers=authed())

    assert response.json() == {
        "ok": False,
        "latency_ms": None,
        "error_code": "CREDENTIAL_UNREADABLE",
    }
    assert upstream.requests == []
    assert SECRET not in response.text
    assert SECRET not in caplog.text


def test_an_unknown_provider_type_is_reported_not_guessed(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    upstream = UpstreamLog(models_ok)
    client = configured(gateway, upstream, account(sealer, provider_type="carrier_pigeon"))

    response = client.post(PROBE, json=body(), headers=authed())

    assert response.json()["error_code"] == "UNSUPPORTED_PROVIDER_TYPE"
    assert upstream.requests == []


def test_unknown_fields_and_bad_ids_are_refused(gateway: GatewayFactory) -> None:
    client = configured(gateway, models_ok)

    extra = client.post(PROBE, json={**body(), "base_url": "http://evil.test"}, headers=authed())
    malformed = client.post(
        PROBE, json={"org_id": "x", "provider_account_id": "y"}, headers=authed()
    )

    # An endpoint can never be supplied by the caller: the stored one is the only one used.
    assert extra.status_code in (400,)
    assert malformed.status_code == 400
