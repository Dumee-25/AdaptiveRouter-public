"""/internal/v1/lab/*: what the gateway does for Tenax Lab (ADR 0030).

The properties that matter: the routes need the internal token and do not exist
without one; a project is only reachable through its own organization; the
snapshot is a faithful, credential-free document of the routing state; and a live
call is re-checked against the live state and the operator's Lab host list, goes
through the same admission, budget and metering as an application's request, is
recorded with ``origin = 'lab'`` and never teaches the router.
"""

import json
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx2
from adaptive_router.snapshots import RoutingSnapshotDocument
from tenax_security.vault import CredentialSealer

from app.routing.snapshot import OutputStatsRecord
from tests.conftest import (
    ORG_ID,
    PROJECT_ID,
    USAGE_CHUNK,
    FakeRoutingStore,
    GatewayFactory,
    RecordingLedger,
    RecordingWriter,
    UpstreamLog,
    catalog_of,
    delta_chunk,
    deployment_id_for,
    event_stream_response,
    make_deployment,
    policy_document,
    sealed_for,
    sse_event,
    upstream_ok,
)

TOKEN = "internal-token-0123456789-abcdefghij-XYZ"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SNAPSHOT = "/internal/v1/lab/snapshot"
EXECUTE = "/internal/v1/lab/execute"
SECRET = "sk-live-SENTINEL-provider-secret-0003"


def two_deployments() -> Any:
    return catalog_of(make_deployment("alpha"), make_deployment("beta"))


def routing(**kwargs: Any) -> FakeRoutingStore:
    catalog = two_deployments()
    return FakeRoutingStore(policy_document(["alpha", "beta"]), catalog=catalog, **kwargs)


def lab_gateway(
    gateway: GatewayFactory,
    handler: Any = upstream_ok,
    *,
    store: FakeRoutingStore | None = None,
    lab_hosts: str = "upstream.test",
    **settings: Any,
) -> Any:
    return gateway(
        handler,
        routing=store or routing(),
        internal_api_token=TOKEN,
        upstream_allowed_hosts="upstream.test",
        lab_live_allowed_hosts=lab_hosts,
        **settings,
    )


def policy(**overrides: Any) -> dict[str, Any]:
    return policy_document(["alpha", "beta"], **overrides).model_dump(mode="json")


def execute_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "org_id": str(ORG_ID),
        "project_id": str(PROJECT_ID),
        "purpose": "benchmark",
        "task_class": "general",
        "policy": policy(),
        "targets": [{"alias": "alpha", "deployment_id": str(deployment_id_for("alpha"))}],
        "messages": [{"role": "user", "content": "synthetic workload text"}],
    }
    body.update(overrides)
    return body


# --- who may call them -------------------------------------------------------------------


def test_without_a_token_the_routes_do_not_exist(gateway: GatewayFactory) -> None:
    client = gateway(upstream_ok, routing=routing())

    assert client.post(SNAPSHOT, json={}, headers=AUTH).status_code == 404
    assert client.post(EXECUTE, json={}, headers=AUTH).status_code == 404


def test_the_token_is_required(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream)

    for path, body in ((SNAPSHOT, {}), (EXECUTE, execute_body())):
        response = client.post(path, json=body, headers={"Authorization": "Bearer wrong"})
        assert response.status_code == 401
    assert upstream.requests == []


def test_the_routes_are_not_in_the_public_openapi_document(gateway: GatewayFactory) -> None:
    client = lab_gateway(gateway)

    paths = client.get("/openapi.json").json()["paths"]

    assert not [path for path in paths if path.startswith("/internal")]


# --- the snapshot ------------------------------------------------------------------------


def snapshot_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "org_id": str(ORG_ID),
        "project_id": str(PROJECT_ID),
        "task_classes": ["general", "classify"],
    }
    body.update(overrides)
    return body


def test_the_snapshot_is_the_routing_state_as_a_document(gateway: GatewayFactory) -> None:
    store = routing(output_stats=OutputStatsRecord())
    client = lab_gateway(gateway, store=store)

    response = client.post(SNAPSHOT, json=snapshot_body(), headers=AUTH)

    assert response.status_code == 200
    payload = response.json()
    assert payload["found"] is True
    document = RoutingSnapshotDocument.model_validate(payload["snapshot"])
    assert [entry.alias for entry in document.deployments] == ["alpha", "beta"]
    alpha = document.deployment("alpha")
    assert alpha is not None
    assert alpha.deployment_id == str(deployment_id_for("alpha"))
    assert alpha.host == "upstream.test"
    assert alpha.model_id == "upstream-model"
    assert sorted(document.evidence) == ["classify", "general"]
    assert document.candidates() == store.catalog_value.candidates
    assert sorted(payload["live_allowed_deployment_ids"]) == sorted(
        str(deployment_id_for(alias)) for alias in ("alpha", "beta")
    )


def test_the_snapshot_never_carries_a_credential_or_url(
    gateway: GatewayFactory, sealer: CredentialSealer
) -> None:
    alpha = make_deployment("alpha", base_url="http://upstream.test/v1/secret-path")
    sealed = sealed_for(sealer, alpha, SECRET)
    store = FakeRoutingStore(
        policy_document(["alpha"]), catalog=catalog_of(replace(alpha, sealed_credential=sealed))
    )
    client = lab_gateway(gateway, store=store)

    text = client.post(SNAPSHOT, json=snapshot_body(), headers=AUTH).text

    assert SECRET not in text
    assert "secret-path" not in text
    assert sealed.hex() not in text


def test_a_project_of_another_organization_is_not_found(gateway: GatewayFactory) -> None:
    client = lab_gateway(gateway)

    response = client.post(SNAPSHOT, json=snapshot_body(org_id=str(uuid.uuid4())), headers=AUTH)

    assert response.json() == {
        "found": False,
        "snapshot": None,
        "live_allowed_deployment_ids": [],
    }


def test_hosts_off_the_lab_list_are_not_live_allowed(gateway: GatewayFactory) -> None:
    client = lab_gateway(gateway, lab_hosts="")

    payload = client.post(SNAPSHOT, json=snapshot_body(), headers=AUTH).json()

    assert payload["found"] is True
    assert payload["live_allowed_deployment_ids"] == []


def test_the_snapshot_fails_closed_when_the_state_cannot_be_read(gateway: GatewayFactory) -> None:
    store = routing()
    client = lab_gateway(gateway, store=store)
    store.fail = True

    response = client.post(SNAPSHOT, json=snapshot_body(), headers=AUTH)

    assert response.status_code == 503
    assert response.json()["error"]["retryable"] is True


def test_unknown_fields_are_rejected(gateway: GatewayFactory) -> None:
    client = lab_gateway(gateway)

    response = client.post(SNAPSHOT, json={**snapshot_body(), "extra": 1}, headers=AUTH)

    assert response.status_code == 400


# --- a live call -------------------------------------------------------------------------


def test_a_live_call_is_metered_as_a_lab_request_and_returns_the_text(
    gateway: GatewayFactory, ledger: RecordingLedger, writer: RecordingWriter
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream)

    response = client.post(EXECUTE, json=execute_body(), headers=AUTH)

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "succeeded"
    assert payload["content"] == "hello from the upstream"
    assert payload["served_alias"] == "alpha"
    assert payload["served_deployment_id"] == str(deployment_id_for("alpha"))
    assert payload["attempts"] == 1
    assert payload["input_tokens"] == 3
    assert payload["output_tokens"] == 4
    assert Decimal(payload["cost_usd"]) == Decimal("0.0000019")  # (3*0.10 + 4*0.40) / 1e6
    assert payload["ttfb_ms"] is None  # measured on streamed calls only
    record = ledger.only
    assert record.start.origin == "lab"
    assert record.start.key_id is None
    assert record.start.requested_model == "lab/benchmark"
    assert record.start.request_id == payload["request_id"]
    assert payload["request_id"].startswith("req_")
    assert record.end is not None
    assert record.end.status.value == "succeeded"
    assert len(upstream.requests) == 1
    # A measurement never teaches the router, and records no routing decision.
    assert ledger.decisions == []
    assert writer.shadow == []
    assert writer.observations == []


def test_a_host_off_the_lab_list_is_never_called(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream, lab_hosts="")

    payload = client.post(EXECUTE, json=execute_body(), headers=AUTH).json()

    assert payload["status"] == "refused"
    assert payload["code"] == "LIVE_HOST_NOT_ALLOWED"
    assert upstream.requests == []
    assert ledger.requests == {}


def test_an_alias_that_moved_to_another_deployment_is_refused(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream)
    body = execute_body(targets=[{"alias": "alpha", "deployment_id": str(uuid.uuid4())}])

    payload = client.post(EXECUTE, json=body, headers=AUTH).json()

    assert payload["code"] == "CATALOG_CHANGED"
    assert upstream.requests == []
    assert ledger.requests == {}


def test_the_live_state_is_rechecked_and_constraints_are_never_loosened(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream, store=routing(budget_remaining_usd=Decimal("0")))

    payload = client.post(EXECUTE, json=execute_body(), headers=AUTH).json()

    assert payload["status"] == "refused"
    assert payload["code"] == "NOT_ELIGIBLE"
    assert payload["reasons"] == {"alpha": ["BUDGET_INSUFFICIENT"]}
    assert upstream.requests == []
    assert ledger.requests == {}


def test_a_project_of_another_organization_is_refused(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream)

    payload = client.post(EXECUTE, json=execute_body(org_id=str(uuid.uuid4())), headers=AUTH).json()

    assert payload["code"] == "PROJECT_NOT_FOUND"
    assert upstream.requests == []


def test_an_invalid_policy_is_refused(gateway: GatewayFactory) -> None:
    client = lab_gateway(gateway)

    payload = client.post(
        EXECUTE, json=execute_body(policy={"schema_version": 1}), headers=AUTH
    ).json()

    assert payload == {**payload, "status": "refused", "code": "POLICY_INVALID"}


def test_fallback_follows_the_policy_and_every_attempt_is_metered(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if json.loads(request.content)["model"] == "first-model":
            return httpx2.Response(503, json={"error": {"message": "busy"}})
        return upstream_ok(request)

    catalog = catalog_of(make_deployment("alpha", model="first-model"), make_deployment("beta"))
    store = FakeRoutingStore(policy_document(["alpha", "beta"]), catalog=catalog)
    client = lab_gateway(gateway, handler, store=store)
    reliability = {
        "max_total_attempts": 2,
        "retry_transient_statuses": [503],
        "fallback_before_first_byte": True,
        "fallback_after_first_byte": False,
        "timeout_connect_ms": 3000,
        "timeout_first_byte_ms": 12000,
    }
    body = execute_body(
        policy=policy(reliability=reliability),
        targets=[
            {"alias": "alpha", "deployment_id": str(deployment_id_for("alpha"))},
            {"alias": "beta", "deployment_id": str(deployment_id_for("beta"))},
        ],
    )

    payload = client.post(EXECUTE, json=body, headers=AUTH).json()

    assert payload["status"] == "succeeded"
    assert payload["served_alias"] == "beta"
    assert payload["attempts"] == 2
    assert [a.outcome for a in ledger.only.attempts] == ["failed", "succeeded"]


def test_an_upstream_failure_is_reported_and_closed_in_the_ledger(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    client = lab_gateway(
        gateway, lambda request: httpx2.Response(400, json={"error": {"message": "no"}})
    )

    payload = client.post(EXECUTE, json=execute_body(), headers=AUTH).json()

    assert payload["status"] == "failed"
    assert payload["code"] == "UPSTREAM_REJECTED"
    assert payload["content"] is None
    end = ledger.only.end
    assert end is not None
    assert end.status.value == "failed"


def test_a_streamed_call_measures_time_to_first_byte(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    body = (
        sse_event(delta_chunk("hel"))
        + sse_event(delta_chunk("lo"))
        + sse_event(USAGE_CHUNK)
        + sse_event("[DONE]")
    )
    client = lab_gateway(gateway, lambda request: event_stream_response(body))

    payload = client.post(EXECUTE, json=execute_body(stream=True), headers=AUTH).json()

    assert payload["status"] == "succeeded"
    assert payload["content"] == "hello"
    assert payload["ttfb_ms"] is not None
    assert payload["ttfb_ms"] >= 0
    assert payload["output_tokens"] == 4
    assert ledger.only.start.streamed is True


def test_metering_unavailable_fails_closed(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = lab_gateway(gateway, upstream)
    ledger.fail_begin = True

    response = client.post(EXECUTE, json=execute_body(), headers=AUTH)

    assert response.status_code == 503
    assert upstream.requests == []


def test_a_lab_host_not_on_the_egress_list_is_not_reachable(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(
        upstream,
        routing=routing(),
        internal_api_token=TOKEN,
        upstream_allowed_hosts="other.test",
        lab_live_allowed_hosts="upstream.test",
    )

    payload = client.post(EXECUTE, json=execute_body(), headers=AUTH).json()

    # Lab reaches only hosts that are on both lists.
    assert payload["status"] == "refused"
    assert payload["code"] == "LIVE_HOST_NOT_ALLOWED"
    assert upstream.requests == []
