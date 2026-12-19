"""Two listeners and the metrics they expose (ADR 0033).

The public port serves applications and nothing internal; the internal port
serves the control plane, ``/metrics`` and health, nothing else. A path on the
wrong port is answered as an unknown path, so the public port does not reveal
what the internal one has. Metric labels come from fixed vocabularies: nothing a
tenant names (a policy, a task class, an e-mail) becomes a label.
"""

import re
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.listeners import ListenerSeparationMiddleware
from app.metrics import code_label, provider_label, strategy_label, task_class_label
from tests.conftest import (
    AUTH,
    VALID_REQUEST,
    GatewayFactory,
    RecordingLedger,
    catalog_of,
    make_deployment,
    upstream_ok,
)

PATH = "/v1/chat/completions"
TOKEN = "internal-token-0123456789-abcdefghij-XYZ"
INTERNAL = "http://testserver:9090"  # the test client's default port is 80
PUBLIC_ONLY_ERROR = {"code": "INVALID_REQUEST", "message": "No such endpoint."}


def split(gateway: GatewayFactory, handler: Any = upstream_ok, **settings: Any) -> TestClient:
    return gateway(handler, internal_port=9090, internal_api_token=TOKEN, **settings)


def sample(text: str, name: str, **labels: str) -> float | None:
    """The value of one sample in a Prometheus exposition, or None if absent."""
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        match = re.fullmatch(r"([a-zA-Z_:][\w:]*)(\{(.*)\})? (\S+)", line)
        if match is None or match.group(1) != name:
            continue
        found = dict(re.findall(r'(\w+)="([^"]*)"', match.group(3) or ""))
        if found == labels:
            return float(match.group(4))
    return None


def scrape(client: TestClient) -> str:
    response = client.get(f"{INTERNAL}/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    return response.text


# --- which listener serves what ------------------------------------------------------------------


def test_the_public_port_does_not_serve_internal_paths(gateway: GatewayFactory) -> None:
    client = split(gateway)

    for method, path in [
        ("GET", "/metrics"),
        ("POST", "/internal/v1/probe"),
        ("POST", "/internal/v1/lab/execute"),
        ("GET", "/internal/v1/anything"),
    ]:
        response = client.request(method, path, headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 404, path
        error = response.json()["error"]
        assert {k: error[k] for k in PUBLIC_ONLY_ERROR} == PUBLIC_ONLY_ERROR
        # Exactly what an unknown path gets: the route's existence is not revealed.
        unknown = client.request(method, "/no-such-path").json()["error"]
        assert {k: unknown[k] for k in PUBLIC_ONLY_ERROR} == PUBLIC_ONLY_ERROR


def test_the_internal_port_serves_only_the_control_plane_and_health(
    gateway: GatewayFactory,
) -> None:
    client = split(gateway)

    assert client.get(f"{INTERNAL}/health/live").status_code == 200
    assert client.get(f"{INTERNAL}/health/ready").status_code == 200
    assert client.get(f"{INTERNAL}/metrics").status_code == 200
    # The internal routes are there, still behind their token.
    assert client.post(f"{INTERNAL}/internal/v1/probe", json={}).status_code == 401
    # Applications are not served on it.
    response = client.post(f"{INTERNAL}{PATH}", json=VALID_REQUEST, headers=AUTH)
    assert response.status_code == 404
    assert client.get(f"{INTERNAL}/v1/models", headers=AUTH).status_code == 404
    assert client.get(f"{INTERNAL}/openapi.json").status_code == 404


def test_the_public_port_still_serves_applications_and_health(gateway: GatewayFactory) -> None:
    client = split(gateway)

    assert client.post(PATH, json=VALID_REQUEST, headers=AUTH).status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_with_one_listener_metrics_do_not_exist(gateway: GatewayFactory) -> None:
    """Without an internal port there is nowhere private to put them."""
    client = gateway(internal_api_token=TOKEN)

    assert client.get("/metrics").status_code == 404
    # The internal routes stay where they were, behind their token (development).
    assert client.post("/internal/v1/probe", json={}).status_code == 401


@pytest.mark.anyio
async def test_non_http_scopes_pass_through() -> None:
    seen: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    middleware = ListenerSeparationMiddleware(app, internal_port=9090)
    await middleware({"type": "lifespan"}, None, None)  # type: ignore[arg-type]

    assert seen == ["lifespan"]


def test_interactive_docs_are_served_in_development_only(gateway: GatewayFactory) -> None:
    assert gateway(app_env="development").get("/docs").status_code == 200
    production = gateway(app_env="production", dev_encryption_key=None)
    assert production.get("/docs").status_code == 404
    assert production.get("/redoc").status_code == 404
    assert production.get("/openapi.json").status_code == 200  # the contract stays


# --- what is counted -----------------------------------------------------------------------------


def test_a_served_request_is_counted_with_bounded_labels(gateway: GatewayFactory) -> None:
    client = split(gateway)

    assert client.post(PATH, json=VALID_REQUEST, headers=AUTH).status_code == 200
    text = scrape(client)

    assert sample(
        text, "tenax_requests_total", status="ok", strategy="priority", task_class="general"
    )
    assert sample(text, "tenax_upstream_attempts_total", provider="mock", error_class="none") == 1
    assert sample(text, "tenax_gateway_routing_seconds_count") == 1
    assert sample(text, "tenax_gateway_overhead_seconds_count", stream="false") == 1
    assert sample(text, "tenax_upstream_first_token_seconds_count", provider="mock") == 1
    assert sample(text, "tenax_upstream_duration_seconds_count", provider="mock") == 1
    assert sample(text, "tenax_telemetry_events_dropped_total") == 0
    # The deployment's circuit, as last seen: closed.
    gauges = [
        line for line in text.splitlines() if line.startswith("tenax_provider_circuit_state{")
    ]
    assert len(gauges) == 1
    assert gauges[0].endswith(" 0.0")


def test_refusals_before_routing_are_counted_by_code(gateway: GatewayFactory) -> None:
    client = split(gateway)

    client.post(PATH, json=VALID_REQUEST)  # no key
    client.post(PATH, json={**VALID_REQUEST, "model": "no-such-alias"}, headers=AUTH)
    client.post(PATH, json={"model": "tenax/auto"}, headers=AUTH)  # no messages
    client.get("/no-such-path")  # not a request to the API: not counted
    text = scrape(client)

    assert sample(text, "tenax_requests_refused_total", code="unauthorized") == 1
    assert sample(text, "tenax_requests_refused_total", code="unknown_model_alias") == 1
    assert sample(text, "tenax_requests_refused_total", code="invalid_request") == 1
    assert "tenax_requests_total{" not in text  # nothing was governed


def test_a_request_that_cannot_be_recorded_is_counted_as_refused(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    ledger.fail_begin = True
    client = split(gateway)

    assert client.post(PATH, json=VALID_REQUEST, headers=AUTH).status_code == 503
    text = scrape(client)

    assert sample(text, "tenax_requests_refused_total", code="internal_error") == 1
    assert ledger.decisions == []  # neither the request nor its decision


def test_tenant_names_never_become_labels(gateway: GatewayFactory) -> None:
    secret_class = "acme-secret-project-codename"
    client = split(gateway, catalog=catalog_of(make_deployment("acme-private-alias")))

    client.post(PATH, json=VALID_REQUEST, headers={**AUTH, "x-tenax-task-class": secret_class})
    client.post(PATH, json=VALID_REQUEST, headers={**AUTH, "x-tenax-policy": "acme-policy"})
    assert client.post(PATH, json=VALID_REQUEST, headers=AUTH).status_code == 200
    text = scrape(client)

    for name in (secret_class, "acme-policy", "acme-private-alias"):
        assert name not in text
    assert sample(text, "tenax_upstream_attempts_total", provider="mock", error_class="none")


def test_a_streamed_request_counts_its_overhead_to_the_first_chunk(
    gateway: GatewayFactory,
) -> None:
    def stream(request: httpx2.Request) -> httpx2.Response:
        body = (
            b'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m",'
            b'"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})

    client = split(gateway, stream)
    response = client.post(PATH, json={**VALID_REQUEST, "stream": True}, headers=AUTH)
    assert response.status_code == 200
    text = scrape(client)

    assert sample(text, "tenax_gateway_overhead_seconds_count", stream="true") == 1
    assert sample(
        text, "tenax_requests_total", status="ok", strategy="priority", task_class="general"
    )


# --- the label vocabularies -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [("general", "general"), ("code", "code"), ("my-own-class", "other"), (None, "none")],
)
def test_task_classes_outside_the_built_in_set_are_other(value: str | None, expected: str) -> None:
    assert task_class_label(value) == expected


def test_label_vocabularies_are_closed() -> None:
    assert strategy_label("lowest_estimated_cost") == "lowest_estimated_cost"
    assert strategy_label("explicit") == "explicit"
    assert strategy_label("acme") == "other"
    assert provider_label("ollama") == "ollama"
    assert provider_label("acme") == "other"
    assert code_label("BUDGET_INSUFFICIENT") == "budget_insufficient"
    assert code_label('a b{c}="d"' + "x" * 80) == ("abcd" + "x" * 36)
    assert code_label(None) == "none"
