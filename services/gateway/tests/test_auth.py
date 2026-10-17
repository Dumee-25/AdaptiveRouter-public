from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.auth.dependency import check_key
from app.errors import ErrorCode, GatewayError
from tests.conftest import (
    AUTH,
    DEV_KEY,
    VALID_REQUEST,
    FakeKeyStore,
    GatewayFactory,
    RecordingWriter,
    UpstreamLog,
    key_record,
    upstream_ok,
    wait_until,
)

PATH = "/v1/chat/completions"
NOW = datetime(2026, 10, 12, 12, 0, tzinfo=UTC)


def error_of(response: Any) -> dict[str, Any]:
    error: dict[str, Any] = response.json()["error"]
    assert error["request_id"].startswith("req_")
    return error


# --- the decision, in isolation ---------------------------------------------


def test_a_good_key_yields_its_project_context() -> None:
    context = check_key(key_record(), now=NOW)

    assert context.project_id == key_record().project_id
    assert context.task_classes == ("general", "classify", "summarize")


@pytest.mark.parametrize(
    "record",
    [
        None,
        key_record(revoked_at=NOW - timedelta(days=1)),
        key_record(expires_at=NOW - timedelta(seconds=1)),
        key_record(expires_at=NOW),  # expiry is exclusive
    ],
)
def test_unknown_revoked_and_expired_keys_are_unauthorized(record: Any) -> None:
    with pytest.raises(GatewayError) as info:
        check_key(record, now=NOW)

    assert info.value.code is ErrorCode.UNAUTHORIZED
    assert info.value.message == "Invalid API key."


def test_a_key_that_expires_later_is_valid() -> None:
    check_key(key_record(expires_at=NOW + timedelta(seconds=1)), now=NOW)


def test_an_inactive_organization_is_forbidden() -> None:
    with pytest.raises(GatewayError) as info:
        check_key(key_record(org_status="suspended"), now=NOW)

    assert info.value.code is ErrorCode.FORBIDDEN


def test_a_key_without_the_inference_scope_is_forbidden() -> None:
    with pytest.raises(GatewayError) as info:
        check_key(key_record(scopes=frozenset({"read"})), now=NOW)

    assert info.value.code is ErrorCode.FORBIDDEN


# --- through the endpoint ---------------------------------------------------


def test_a_missing_header_is_unauthorized_and_never_reaches_the_upstream(
    gateway: GatewayFactory, key_store: FakeKeyStore
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(PATH, json=VALID_REQUEST)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    error = error_of(response)
    assert error["code"] == "UNAUTHORIZED"
    assert "Authorization: Bearer" in error["message"]
    assert key_store.lookups == 0
    assert upstream.requests == []


@pytest.mark.parametrize(
    "header",
    [
        f"Basic {DEV_KEY}",
        "Bearer not-a-tenax-key",
        "Bearer " + "x" * 600,
        "Bearer",
        f"Token {DEV_KEY}",
    ],
)
def test_other_schemes_and_malformed_keys_are_unauthorized_without_a_lookup(
    gateway: GatewayFactory, key_store: FakeKeyStore, header: str
) -> None:
    client = gateway()

    response = client.post(PATH, json=VALID_REQUEST, headers={"Authorization": header})

    assert response.status_code == 401
    assert key_store.lookups == 0


def test_unknown_revoked_and_expired_keys_are_indistinguishable(
    gateway: GatewayFactory,
) -> None:
    bodies: list[dict[str, Any]] = []
    for record in (
        None,
        key_record(revoked_at=datetime(2020, 1, 1, tzinfo=UTC)),
        key_record(expires_at=datetime(2020, 1, 1, tzinfo=UTC)),
    ):
        client = gateway(store=FakeKeyStore(record))
        response = client.post(PATH, json=VALID_REQUEST, headers=AUTH)
        assert response.status_code == 401
        error = error_of(response)
        error.pop("request_id")
        bodies.append(error)

    assert bodies[0] == bodies[1] == bodies[2]


def test_a_forbidden_key_gets_403(gateway: GatewayFactory) -> None:
    client = gateway(store=FakeKeyStore(key_record(scopes=frozenset())))

    response = client.post(PATH, json=VALID_REQUEST, headers=AUTH)

    assert response.status_code == 403
    assert error_of(response)["code"] == "FORBIDDEN"


def test_a_database_outage_fails_closed_and_is_retryable(
    gateway: GatewayFactory, key_store: FakeKeyStore
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)
    key_store.fail = True

    response = client.post(PATH, json=VALID_REQUEST, headers=AUTH)

    assert response.status_code == 503
    error = error_of(response)
    assert error["code"] == "INTERNAL_ERROR"
    assert error["retryable"] is True
    assert "database" not in response.text.lower()
    assert upstream.requests == []


def test_revocation_takes_effect_on_the_next_request(
    gateway: GatewayFactory, key_store: FakeKeyStore
) -> None:
    client = gateway()
    assert client.post(PATH, json=VALID_REQUEST, headers=AUTH).status_code == 200

    for digest, record in list(key_store.records.items()):
        key_store.records[digest] = key_record(revoked_at=datetime.now(UTC))
        assert record is not None

    assert client.post(PATH, json=VALID_REQUEST, headers=AUTH).status_code == 401


def test_authentication_comes_before_field_validation(gateway: GatewayFactory) -> None:
    client = gateway()

    response = client.post(PATH, json={"model": "tenax/auto"})  # invalid, and no key

    assert response.status_code == 401


def test_the_clients_key_is_never_sent_upstream(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream)

    response = client.post(PATH, json=VALID_REQUEST, headers=AUTH)

    assert response.status_code == 200
    headers = {k.lower(): v for k, v in upstream.requests[0].headers.items()}
    assert "authorization" not in headers
    assert DEV_KEY not in str(upstream.requests[0].headers)


# --- "last used" ----------------------------------------------------------------------------


def test_an_accepted_key_is_noted_for_its_last_used_time_once_a_minute(
    gateway: GatewayFactory, writer: RecordingWriter
) -> None:
    client = gateway(UpstreamLog(upstream_ok))

    for _ in range(5):
        assert client.get("/v1/models", headers=AUTH).status_code == 200
    wait_until(lambda: len(writer.key_usage) >= 1)

    assert [usage.key_id for usage in writer.key_usage] == [key_record().key_id]  # one, not five


def test_a_rejected_key_is_not_noted(gateway: GatewayFactory, writer: RecordingWriter) -> None:
    client = gateway(UpstreamLog(upstream_ok))

    response = client.get("/v1/models", headers={"Authorization": "Bearer tx_test_" + "z" * 43})
    client.get("/v1/models", headers=AUTH)  # a later good call proves the recorder is running
    wait_until(lambda: len(writer.key_usage) >= 1)

    assert response.status_code == 401
    assert len(writer.key_usage) == 1  # only the accepted request left a mark


def test_a_failing_database_does_not_fail_the_authenticated_request(
    gateway: GatewayFactory, writer: RecordingWriter
) -> None:
    writer.fail = True
    client = gateway(UpstreamLog(upstream_ok))

    response = client.get("/v1/models", headers=AUTH)

    assert response.status_code == 200
