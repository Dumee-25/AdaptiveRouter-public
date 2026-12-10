"""Provider credentials in the gateway: sealed at rest, opened for one call, never shown.

The control API seals a credential to a public key, bound to the organization and
provider account that own it. The gateway holds the private key and opens it only
when it is about to call that account's provider. These tests drive the whole
request path with sealed credentials, as the catalog store delivers them.
"""

import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from tenax_security.vault import CredentialSealer, credential_context, generate_keypair

from app.providers.base import Deployment
from tests.conftest import (
    AUTH,
    VALID_REQUEST,
    AsgiCall,
    GatewayFactory,
    UpstreamLog,
    account_id_for,
    catalog_of,
    default_routing_store,
    delta_chunk,
    event_stream_response,
    make_deployment,
    sealed_for,
    sse_event,
    sse_events,
    upstream_ok,
)

PATH = "/v1/chat/completions"
SECRET = "sk-live-SENTINEL-provider-secret-0001"
UNUSABLE = "The provider credential could not be used."


def sealed_deployment(
    sealer: CredentialSealer, secret: str = SECRET, **overrides: Any
) -> Deployment:
    """A catalog deployment as the store builds it: the credential present, and sealed."""
    plain = make_deployment("mock-ok", **overrides)
    return replace(plain, sealed_credential=sealed_for(sealer, plain, secret))


def call(client: Any) -> httpx2.Response:
    response: httpx2.Response = client.post(PATH, json=VALID_REQUEST, headers=AUTH)
    return response


# --- the normal path ----------------------------------------------------------------


def test_a_sealed_credential_is_opened_for_the_call_and_sent_upstream(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog_of(sealed_deployment(sealer)))

    response = call(client)

    assert response.status_code == 200
    assert upstream.requests[0].headers["authorization"] == f"Bearer {SECRET}"


def test_the_opened_secret_is_never_returned_logged_or_kept(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    configured = sealed_deployment(sealer)
    client = gateway(UpstreamLog(upstream_ok), catalog=catalog_of(configured))

    with caplog.at_level(logging.DEBUG):
        response = call(client)

    assert SECRET not in response.text
    assert SECRET not in str(response.headers)
    assert SECRET not in caplog.text
    # What the gateway keeps between requests is the sealed blob, and it does not print.
    assert configured.api_key is None
    assert SECRET not in repr(configured)
    assert repr(configured.sealed_credential) not in repr(configured)


def test_a_deployment_without_a_credential_sends_no_authorization(
    gateway: GatewayFactory,
) -> None:
    upstream = UpstreamLog(upstream_ok)  # a local model that needs no key
    client = gateway(upstream, catalog=catalog_of(make_deployment("mock-ok")))

    response = call(client)

    assert response.status_code == 200
    assert "authorization" not in upstream.requests[0].headers


def test_a_rotated_credential_is_used_by_the_next_request(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    upstream = UpstreamLog(upstream_ok)
    before = catalog_of(sealed_deployment(sealer, "first-secret-value"))
    routing = default_routing_store(before)
    client = gateway(upstream, routing=routing)

    call(client)
    routing.catalog_value = catalog_of(sealed_deployment(sealer, "second-secret-value"))
    call(client)

    assert [r.headers["authorization"] for r in upstream.requests] == [
        "Bearer first-secret-value",
        "Bearer second-secret-value",
    ]


# --- fail closed --------------------------------------------------------------------


def assert_refused_without_calling_upstream(
    response: httpx2.Response, upstream: UpstreamLog, caplog: pytest.LogCaptureFixture
) -> None:
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["message"] == UNUSABLE
    assert upstream.requests == []
    assert SECRET not in response.text
    assert SECRET not in caplog.text


def test_a_blob_sealed_for_another_account_is_refused(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    # Another tenant's credential row copied onto this deployment: it was sealed
    # for a different account, so it must not open here.
    plain = make_deployment("mock-ok")
    foreign = sealer.seal(
        SECRET, context=credential_context(plain.org_id, account_id_for("someone-else"))
    )
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog_of(replace(plain, sealed_credential=foreign)))

    with caplog.at_level(logging.DEBUG):
        response = call(client)

    assert_refused_without_calling_upstream(response, upstream, caplog)


def test_a_blob_sealed_for_another_organization_is_refused(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    plain = make_deployment("mock-ok")
    foreign = sealer.seal(
        SECRET, context=credential_context(uuid.uuid4(), plain.provider_account_id)
    )
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog_of(replace(plain, sealed_credential=foreign)))

    with caplog.at_level(logging.DEBUG):
        response = call(client)

    assert_refused_without_calling_upstream(response, upstream, caplog)


def test_a_tampered_credential_is_refused(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    configured = sealed_deployment(sealer)
    assert configured.sealed_credential is not None
    damaged = bytearray(configured.sealed_credential)
    damaged[-1] ^= 0x01
    upstream = UpstreamLog(upstream_ok)
    client = gateway(
        upstream, catalog=catalog_of(replace(configured, sealed_credential=bytes(damaged)))
    )

    with caplog.at_level(logging.DEBUG):
        response = call(client)

    assert_refused_without_calling_upstream(response, upstream, caplog)


def test_a_credential_sealed_to_a_key_the_gateway_no_longer_holds_is_refused(
    gateway: GatewayFactory, caplog: pytest.LogCaptureFixture
) -> None:
    _private, public = generate_keypair()
    retired = CredentialSealer({"retired-2025": public}, "retired-2025")
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog_of(sealed_deployment(retired)))

    with caplog.at_level(logging.DEBUG):
        response = call(client)

    assert_refused_without_calling_upstream(response, upstream, caplog)


def test_a_sealed_credential_without_an_owner_is_refused(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    ownerless = replace(sealed_deployment(sealer), org_id=None)
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog_of(ownerless))

    with caplog.at_level(logging.DEBUG):
        response = call(client)

    assert_refused_without_calling_upstream(response, upstream, caplog)


def test_an_unopenable_credential_names_the_account_but_not_the_secret(
    gateway: GatewayFactory, sealer: CredentialSealer, caplog: pytest.LogCaptureFixture
) -> None:
    configured = sealed_deployment(sealer)
    assert configured.sealed_credential is not None
    client = gateway(
        UpstreamLog(upstream_ok),
        catalog=catalog_of(replace(configured, sealed_credential=b"not a sealed credential")),
    )

    with caplog.at_level(logging.ERROR):
        call(client)

    assert str(configured.provider_account_id) in caplog.text  # the operator can find the row
    assert SECRET not in caplog.text


# --- streaming ----------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_streamed_call_uses_the_opened_credential(
    running_app: Any, sealer: CredentialSealer
) -> None:
    seen: list[str | None] = []

    async def events() -> AsyncIterator[bytes]:
        yield sse_event(delta_chunk("Hel"))
        yield sse_event(delta_chunk("lo"))
        yield sse_event("[DONE]")

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("authorization"))
        return event_stream_response(events())

    app = await running_app(handler, catalog=catalog_of(sealed_deployment(sealer)))

    streamed = AsgiCall(app, {**VALID_REQUEST, "stream": True}, AUTH)
    await streamed.start()
    body = await streamed.read_all()
    await streamed.close()

    assert streamed.status == 200
    assert seen == [f"Bearer {SECRET}"]
    assert SECRET not in body.decode()
    assert sse_events(body)[-1] == "[DONE]"


@pytest.mark.anyio
async def test_a_streamed_request_with_an_unopenable_credential_is_an_ordinary_error(
    running_app: Any, sealer: CredentialSealer
) -> None:
    configured = sealed_deployment(sealer)
    plain = replace(configured, sealed_credential=b"garbage-that-is-not-a-blob")
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return upstream_ok(request)

    app = await running_app(handler, catalog=catalog_of(plain))

    streamed = AsgiCall(app, {**VALID_REQUEST, "stream": True}, AUTH)
    await streamed.start()
    body = await streamed.read_all()
    await streamed.close()

    # Refused before anything was streamed: a JSON error, not a broken event stream.
    assert streamed.status == 500
    assert streamed.headers["content-type"].startswith("application/json")
    assert UNUSABLE in body.decode()
    assert calls == []
