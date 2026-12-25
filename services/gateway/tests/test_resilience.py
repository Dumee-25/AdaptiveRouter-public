"""Retries, fallback, circuit breakers, rate limits and budgets through the gateway.

SPEC.md section 18.3: fallback on an early 503, 429 or first-byte timeout; no
fallback after a streamed delta; a client disconnect leaves usage uncertain and
releases everything; concurrent calls never overspend a hard budget; a Redis
outage fails closed; rate limits and concurrency limits hold.

The upstream is ``httpx2.MockTransport``; each deployment has its own model name,
so the handler can answer for each one differently.
"""

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable, MutableMapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import fakeredis
import httpx2
import pytest
import sqlalchemy as sa
from adaptive_router import RateCard, cost_usd, estimate_input_tokens
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.tables import metadata
from app.catalog import Catalog, Governance
from app.metering.ledger import (
    AttemptRecord,
    LastAttempt,
    RequestEnd,
    RequestStart,
    RequestStatus,
    Reservation,
    SqlLedger,
)
from app.metering.tables import budget_accounts, budget_periods, inference_requests
from app.routing.decision_record import ServedDecision
from app.routing.snapshot import RoutingSnapshot
from tests.conftest import (
    AUTH,
    ORG_ID,
    PROJECT_ID,
    UPSTREAM_COMPLETION,
    USAGE_CHUNK,
    AsgiCall,
    FakeKeyStore,
    FakeRoutingStore,
    GatewayFactory,
    RecordingLedger,
    catalog_of,
    delta_chunk,
    deployment_id_for,
    event_stream_response,
    key_record,
    make_deployment,
    policy_document,
    sse_event,
    sse_events,
    stalled_query,
)

pytestmark = pytest.mark.anyio

REQUEST: dict[str, Any] = {
    "model": "tenax/auto",
    "messages": [{"role": "user", "content": "Say hello."}],
    "max_tokens": 100,
}
TEST_RATE = RateCard("USD", Decimal("0.10"), Decimal("0.40"), "admin_declared", False)
# What one REQUEST reserves on a test deployment: its input estimate and max_tokens.
RESERVATION = cost_usd(
    TEST_RATE, input_tokens=estimate_input_tokens(len("Say hello.")).tokens, output_tokens=100
)


def two_deployments(**governance: Governance) -> Catalog:
    """``a`` first, ``b`` its backup. Each answers to its own model name."""
    a = make_deployment("a", model="model-a")
    b = make_deployment("b", model="model-b")
    built = catalog_of(a, b)
    return Catalog(
        deployments=built.deployments, candidates=built.candidates, governance=governance
    )


def resilient(
    *,
    attempts: int = 3,
    statuses: tuple[int, ...] = (429, 502, 503, 504),
    fallback: bool = True,
    deadline_ms: int = 25000,
    aliases: tuple[str, ...] = ("a", "b"),
) -> FakeRoutingStore:
    document = policy_document(
        list(aliases),
        constraints={
            "max_estimated_request_cost_usd": "1.00",
            "deadline_ms": deadline_ms,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
        reliability={
            "max_total_attempts": attempts,
            "retry_transient_statuses": list(statuses),
            "fallback_before_first_byte": fallback,
            "fallback_after_first_byte": False,
            "timeout_connect_ms": 3000,
            "timeout_first_byte_ms": 12000,
        },
    )
    return FakeRoutingStore(document)


# A handler: returns a response, or a coroutine that produces one.
Answer = Callable[[httpx2.Request], Any]


class Upstream:
    """Answers per model, and remembers which model each call went to."""

    def __init__(self, **answers: Any) -> None:
        self._answers = {model: a if isinstance(a, list) else [a] for model, a in answers.items()}
        self.calls: list[str] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        model = json.loads(request.content)["model"]
        self.calls.append(model)
        answers = self._answers[model]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        result = answer(request)
        if asyncio.iscoroutine(result):
            result = await result
        assert isinstance(result, httpx2.Response)
        return result


def ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=UPSTREAM_COMPLETION)


def status(code: int, **headers: str) -> Answer:
    return lambda request: httpx2.Response(code, headers=headers, json={"error": "upstream detail"})


def slow(seconds: float) -> Answer:
    async def answer(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(seconds)
        return httpx2.Response(200, json=UPSTREAM_COMPLETION)

    return answer


def streaming_ok(request: httpx2.Request) -> httpx2.Response:
    body = sse_event(delta_chunk("Hel")) + sse_event(delta_chunk("lo"))
    body += sse_event(USAGE_CHUNK) + sse_event("[DONE]")
    return event_stream_response(body)


def stream_body(request: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**(request or REQUEST), "stream": True}


def kinds(ledger: RecordingLedger) -> list[tuple[str, str, str]]:
    return [(a.kind, a.outcome, a.alias) for a in ledger.only.attempts]


# --- fallback and retries ---------------------------------------------------------------


def test_an_early_503_falls_back_to_the_next_eligible_alias(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": status(503), "model-b": ok})
    client = gateway(
        upstream, catalog=two_deployments(), routing=resilient(), expose_route_details=True
    )

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert response.headers["x-tenax-model"] == "b"  # the alias that served it
    assert upstream.calls == ["model-a", "model-b"]
    assert kinds(ledger) == [("initial", "failed", "a"), ("fallback", "succeeded", "b")]
    first = ledger.only.attempts[0]
    assert (first.response_status, first.error_type, first.usage_status) == (
        503,
        "unavailable",
        "none",
    )
    assert first.cost is None  # an error response used nothing
    end = ledger.only.end
    assert end is not None
    assert (end.status, end.attempt_count, end.served_alias) == (RequestStatus.SUCCEEDED, 2, "b")


def test_an_early_429_falls_back_too(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": status(429, **{"Retry-After": "1"}), "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert upstream.calls == ["model-a", "model-b"]


def test_a_first_byte_timeout_falls_back(gateway: GatewayFactory, ledger: RecordingLedger) -> None:
    a = make_deployment("a", model="model-a", request_deadline_seconds=0.2)
    b = make_deployment("b", model="model-b")
    upstream = Upstream(**{"model-a": slow(2), "model-b": ok})
    client = gateway(upstream, catalog=catalog_of(a, b), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert kinds(ledger) == [("initial", "failed", "a"), ("fallback", "succeeded", "b")]
    timed_out = ledger.only.attempts[0]
    # The request may have reached the model, so its usage is uncertain, not zero.
    assert timed_out.error_type == "timeout"
    assert timed_out.usage_status == "uncertain"
    assert timed_out.cost is not None
    assert timed_out.cost.uncertain is True
    assert timed_out.cost.source == "reservation_upper_bound"


def test_with_no_other_alias_the_same_deployment_is_retried(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": [status(503), ok]})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(fallback=False))

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert upstream.calls == ["model-a", "model-a"]
    assert kinds(ledger) == [("initial", "failed", "a"), ("retry", "succeeded", "a")]


def test_a_retry_after_beyond_the_deadline_is_not_waited_for(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": status(429, **{"Retry-After": "3600"})})
    client = gateway(
        upstream, catalog=two_deployments(), routing=resilient(fallback=False, deadline_ms=5000)
    )

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    assert response.headers["retry-after"] == "3600"
    assert upstream.calls == ["model-a"]
    end = ledger.only.end
    assert end is not None
    assert (end.status, end.error_code) == (RequestStatus.FAILED, "UPSTREAM_UNAVAILABLE")


def test_attempts_never_exceed_the_policy_limit(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": status(503), "model-b": status(503)})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(attempts=3))

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert upstream.calls == ["model-a", "model-b", "model-b"]  # then a retry of the last


def test_one_attempt_means_no_fallback(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": status(503), "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(attempts=1))

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert upstream.calls == ["model-a"]


def test_a_status_the_policy_does_not_list_is_final(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": status(429), "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(statuses=(503,)))

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert upstream.calls == ["model-a"]


@pytest.mark.parametrize("code", [400, 401, 404, 422])
def test_a_rejection_is_never_retried_or_fallen_back(gateway: GatewayFactory, code: int) -> None:
    upstream = Upstream(**{"model-a": status(code), "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "UPSTREAM_REJECTED"
    assert upstream.calls == ["model-a"]


def test_an_invalid_response_is_not_retried(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": lambda r: httpx2.Response(200, content=b"nope")})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 502
    assert upstream.calls == ["model-a"]


def test_a_named_alias_is_never_replaced_by_another(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": [status(503), ok], "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json={**REQUEST, "model": "a"}, headers=AUTH)

    assert response.status_code == 200
    assert upstream.calls == ["model-a", "model-a"]


def test_a_backup_that_cannot_map_the_request_is_left_out(gateway: GatewayFactory) -> None:
    # b would need an Anthropic mapping for a system message after the conversation
    # began, which does not exist: it is not a valid backup for this request.
    a = make_deployment("a", model="model-a")
    b = make_deployment("b", model="model-b", provider_type="anthropic")
    upstream = Upstream(**{"model-a": status(503), "model-b": ok})
    client = gateway(upstream, catalog=catalog_of(a, b), routing=resilient())
    body = {
        **REQUEST,
        "messages": [
            {"role": "user", "content": "Hi"},
            {"role": "system", "content": "late"},
        ],
    }

    response = client.post("/v1/chat/completions", json=body, headers=AUTH)

    assert response.status_code == 503
    assert upstream.calls == ["model-a", "model-a", "model-a"]


# --- streams --------------------------------------------------------------------------


def test_a_stream_falls_back_before_its_first_chunk(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": status(503), "model-b": streaming_ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=stream_body(), headers=AUTH)

    assert response.status_code == 200
    events = sse_events(response.content)
    assert events[-1] == "[DONE]"
    assert upstream.calls == ["model-a", "model-b"]
    assert kinds(ledger) == [("initial", "failed", "a"), ("fallback", "succeeded", "b")]


def test_a_stream_first_byte_timeout_falls_back(gateway: GatewayFactory) -> None:
    async def stalled(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            await asyncio.sleep(5)
            yield sse_event(delta_chunk("late"))

        return event_stream_response(body())

    a = make_deployment("a", model="model-a", first_byte_timeout_seconds=0.2)
    b = make_deployment("b", model="model-b")
    upstream = Upstream(**{"model-a": stalled, "model-b": streaming_ok})
    client = gateway(upstream, catalog=catalog_of(a, b), routing=resilient())

    response = client.post("/v1/chat/completions", json=stream_body(), headers=AUTH)

    assert response.status_code == 200
    assert sse_events(response.content)[-1] == "[DONE]"
    assert upstream.calls == ["model-a", "model-b"]


def test_a_stream_is_never_continued_by_another_model_after_its_first_chunk(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    def breaks(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            yield sse_event(delta_chunk("partial"))
            raise httpx2.ReadError("connection reset")

        return event_stream_response(body())

    upstream = Upstream(**{"model-a": breaks, "model-b": streaming_ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=stream_body(), headers=AUTH)

    events = sse_events(response.content)
    assert response.status_code == 200
    assert "[DONE]" not in events
    assert json.loads(events[-1])["error"]["code"] == "STREAM_INTERRUPTED"
    assert "partial" in events[0]
    assert upstream.calls == ["model-a"]  # nothing spliced in from b
    attempt = ledger.only.attempts[0]
    assert (attempt.outcome, attempt.usage_status) == ("interrupted", "uncertain")
    assert attempt.cost is not None
    assert attempt.cost.uncertain
    end = ledger.only.end
    assert end is not None
    assert (end.status, end.error_code) == (RequestStatus.INTERRUPTED, "STREAM_INTERRUPTED")
    assert end.cost_uncertain is True


def test_a_completed_stream_is_metered_from_reported_usage(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": streaming_ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=stream_body(), headers=AUTH)

    assert response.status_code == 200
    attempt = ledger.only.attempts[0]
    assert attempt.usage is not None
    assert (attempt.usage.input_tokens, attempt.usage.output_tokens) == (3, 4)
    assert attempt.cost is not None
    assert attempt.cost.amount_usd == cost_usd(TEST_RATE, input_tokens=3, output_tokens=4)
    assert attempt.cost.source == "calculated_from_reported_usage"
    assert attempt.cost.uncertain is False
    end = ledger.only.end
    assert end is not None
    assert end.status is RequestStatus.SUCCEEDED


async def test_a_client_disconnect_releases_everything_and_leaves_usage_uncertain(
    running_app: Callable[..., Any],
    redis_server: fakeredis.FakeServer,
    ledger: RecordingLedger,
) -> None:
    upstream_closed = asyncio.Event()

    def held_open(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            try:
                yield sse_event(delta_chunk("a"))
                await asyncio.sleep(30)
            finally:
                upstream_closed.set()

        return event_stream_response(body())

    store = FakeKeyStore(key_record(max_concurrent_requests=1))
    upstream = Upstream(**{"model-a": [held_open, streaming_ok]})
    app: FastAPI = await running_app(
        upstream, catalog=two_deployments(), routing=resilient(), store=store
    )

    call = await AsgiCall(app, stream_body(), headers=AUTH).start()
    await call.next_chunk()
    call.disconnect()
    await asyncio.wait_for(upstream_closed.wait(), timeout=3.0)
    await call.close()

    first = next(iter(ledger.requests.values()))
    assert first.attempts[0].outcome == "cancelled"
    assert first.attempts[0].usage_status == "uncertain"
    assert first.end is not None
    assert first.end.status is RequestStatus.CANCELLED
    redis = fakeredis.FakeAsyncRedis(server=redis_server)
    leases = [key for key in await redis.keys("*concurrency") if await redis.zcard(key)]
    assert leases == []  # the key's slot and the deployment's slot were both released
    # The key allows one request at a time, and the next one is admitted.
    again = await AsgiCall(app, stream_body(), headers=AUTH).start()
    assert again.status == 200
    await again.read_all()


async def test_a_client_that_leaves_before_the_body_is_read_releases_everything(
    running_app: Callable[..., Any],
    redis_server: fakeredis.FakeServer,
    ledger: RecordingLedger,
) -> None:
    upstream = Upstream(**{"model-a": streaming_ok})
    app: FastAPI = await running_app(upstream, catalog=two_deployments(), routing=resilient())
    sent: list[MutableMapping[str, Any]] = []
    body = json.dumps(stream_body()).encode()
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.start":
            raise OSError("client went away")

    scope = AsgiCall(app, stream_body(), headers=AUTH)._scope
    scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}
    with pytest.raises(Exception):  # noqa: B017, PT011 - the server's own disconnect error
        await app(scope, receive, send)

    request = ledger.only
    assert request.end is not None
    assert request.end.status is RequestStatus.CANCELLED
    redis = fakeredis.FakeAsyncRedis(server=redis_server)
    assert [key for key in await redis.keys("*concurrency") if await redis.zcard(key)] == []


# --- circuit breakers -----------------------------------------------------------------


def test_an_open_circuit_takes_a_deployment_out_of_routing(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": status(503), "model-b": ok})
    client = gateway(
        upstream,
        catalog=two_deployments(),
        routing=resilient(),
        circuit_min_samples=2,
        circuit_failure_ratio=0.5,
    )

    for _ in range(3):
        assert client.post("/v1/chat/completions", json=REQUEST, headers=AUTH).status_code == 200

    # Two failures opened a's circuit; the third request was routed straight to b.
    assert upstream.calls == ["model-a", "model-b", "model-a", "model-b", "model-b"]
    assert len(ledger.decisions) == 3  # written with the request, before it was served
    explanation = ledger.decisions[-1].explanation
    a = next(c for c in explanation["candidates"] if c["deployment"] == "a")
    assert a["reasons"] == ["CIRCUIT_OPEN"]
    assert explanation["selected_deployment"] == "b"


def test_when_every_circuit_is_open_the_answer_is_a_retryable_503(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": status(503), "model-b": status(503)})
    client = gateway(
        upstream,
        catalog=two_deployments(),
        routing=resilient(attempts=2),
        circuit_min_samples=1,
        circuit_failure_ratio=0.5,
        circuit_cooldown_seconds=30,
    )
    client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    assert response.json()["error"]["retryable"] is True
    assert response.headers["retry-after"] == "30"
    assert upstream.calls == ["model-a", "model-b"]  # the second request called nothing


def test_a_full_deployment_is_skipped_for_its_backup(
    gateway: GatewayFactory, ledger: RecordingLedger, redis_server: fakeredis.FakeServer
) -> None:
    upstream = Upstream(**{"model-a": ok, "model-b": ok})
    client = gateway(
        upstream,
        catalog=two_deployments(a=Governance(max_concurrency=1)),
        routing=resilient(),
    )
    # Another request holds a's only slot.
    redis = fakeredis.FakeRedis(server=redis_server)
    slot_key = f"tenax:{{deployment:{deployment_id_for('a')}}}:concurrency"
    redis.zadd(slot_key, {"someone-else": 9e12})

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert upstream.calls == ["model-b"]
    skipped = ledger.only.attempts[0]
    assert (skipped.outcome, skipped.error_type, skipped.alias) == (
        "skipped",
        "CONCURRENCY_FULL",
        "a",
    )
    end = ledger.only.end
    assert end is not None
    assert end.attempt_count == 1


# --- key limits and outages ------------------------------------------------------------


def test_a_key_over_its_request_rate_is_told_when_to_retry(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": ok})
    store = FakeKeyStore(key_record(rate_limit_rpm=2))
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(), store=store)

    statuses = [
        client.post("/v1/chat/completions", json=REQUEST, headers=AUTH).status_code
        for _ in range(2)
    ]
    limited = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert statuses == [200, 200]
    assert limited.status_code == 429
    error = limited.json()["error"]
    assert (error["code"], error["retryable"]) == ("RATE_LIMITED", True)
    assert int(limited.headers["retry-after"]) >= 1
    assert len(upstream.calls) == 2
    assert len(ledger.requests) == 2  # refused before any work was done for it


def test_a_key_token_rate_counts_the_requested_output(gateway: GatewayFactory) -> None:
    upstream = Upstream(**{"model-a": ok})
    store = FakeKeyStore(key_record(rate_limit_tpm=50))
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(), store=store)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)  # max_tokens 100

    assert response.status_code == 429
    assert "token rate" in response.json()["error"]["message"]
    assert upstream.calls == []


async def test_a_key_concurrency_limit_holds_while_a_stream_is_open(
    running_app: Callable[..., Any],
) -> None:
    release = asyncio.Event()

    def held(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            yield sse_event(delta_chunk("a"))
            await release.wait()
            yield sse_event(USAGE_CHUNK)
            yield sse_event("[DONE]")

        return event_stream_response(body())

    store = FakeKeyStore(key_record(max_concurrent_requests=1))
    upstream = Upstream(**{"model-a": [held, ok]})
    app: FastAPI = await running_app(
        upstream, catalog=two_deployments(), routing=resilient(), store=store
    )

    streaming = await AsgiCall(app, stream_body(), headers=AUTH).start()
    second = await AsgiCall(app, REQUEST, headers=AUTH).start()
    await second.read_all()
    release.set()
    await streaming.read_all()
    third = await AsgiCall(app, REQUEST, headers=AUTH).start()
    await third.read_all()

    assert streaming.status == 200
    assert second.status == 429
    assert third.status == 200


@pytest.mark.parametrize("limited", [False, True])
def test_a_redis_outage_fails_closed(
    gateway: GatewayFactory,
    redis_server: fakeredis.FakeServer,
    ledger: RecordingLedger,
    limited: bool,
) -> None:
    upstream = Upstream(**{"model-a": ok})
    store = FakeKeyStore(key_record(rate_limit_rpm=100 if limited else None))
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(), store=store)
    redis_server.connected = False

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    error = response.json()["error"]
    assert (error["code"], error["retryable"]) == ("INTERNAL_ERROR", True)
    assert "temporarily unavailable" in error["message"]
    assert upstream.calls == []


def test_a_request_that_cannot_be_recorded_is_not_served(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": ok})
    ledger.fail_begin = True
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert response.json()["error"]["retryable"] is True
    assert upstream.calls == []


def test_a_budget_store_outage_fails_closed(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": ok})
    ledger.fail_reserve = True
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert upstream.calls == []


def test_a_project_without_a_budget_reserves_nothing_for_its_first_attempt(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    """The routing snapshot, read moments before, already said there is no budget."""
    ledger.fail_reserve = True  # so any reservation would refuse the request
    routing = resilient()
    routing.budgeted = False
    client = gateway(Upstream(**{"model-a": ok}), catalog=two_deployments(), routing=routing)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert [a.outcome for a in ledger.only.attempts] == ["succeeded"]


def test_a_later_attempt_looks_for_a_budget_again(gateway: GatewayFactory) -> None:
    """One may have been set while the first attempt ran."""
    ledger = RecordingLedger(budget_usd=RESERVATION / 2)
    routing = resilient()
    routing.budgeted = False
    upstream = Upstream(**{"model-a": status(503), "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=routing, metering=ledger)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 503
    assert upstream.calls == ["model-a"]
    assert [(a.outcome, a.error_type) for a in ledger.only.attempts] == [
        ("failed", "unavailable"),
        ("skipped", "BUDGET_INSUFFICIENT"),  # the fallback, then a retry of it
        ("skipped", "BUDGET_INSUFFICIENT"),
    ]


@pytest.mark.parametrize("body", [REQUEST, {**REQUEST, "stream": True}])
def test_a_served_request_is_recorded_in_one_write(
    gateway: GatewayFactory, body: dict[str, Any]
) -> None:
    """The attempt that served it goes with its outcome, never on its own (ADR 0045)."""
    ledger = StalledLedger("record_attempt")  # a separate attempt record would hang
    answer = streaming_ok if body.get("stream") else ok
    client = gateway(
        Upstream(**{"model-a": answer}),
        catalog=two_deployments(),
        routing=resilient(),
        metering=ledger,
    )

    response = client.post("/v1/chat/completions", json=body, headers=AUTH)

    assert response.status_code == 200
    assert ledger.closes == 1
    assert [a.outcome for a in ledger.only.attempts] == ["succeeded"]
    assert ledger.only.end is not None
    assert ledger.only.end.status is RequestStatus.SUCCEEDED


def test_a_lost_attempt_record_does_not_fail_the_response(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = Upstream(**{"model-a": ok})
    ledger.fail_record = True
    client = gateway(upstream, catalog=two_deployments(), routing=resilient())

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    # The attempt could not be written; the request was still closed.
    assert ledger.only.attempts == []
    assert ledger.only.end is not None
    assert ledger.only.end.status is RequestStatus.SUCCEEDED


# --- a stalled database (ADR 0044) -----------------------------------------------------

STATE_TIMEOUT = 0.1
# A request that waited out a second timeout, or the 5 s an attempt record used to be
# given, could not pass.
MARGIN = 0.4


class StalledLedger(RecordingLedger):
    """A ledger whose named calls meet a database that has stopped answering."""

    def __init__(self, *stalled: str) -> None:
        super().__init__()
        self.stalled = frozenset(stalled)
        self.reservations = 0
        self.closes = 0

    async def begin(self, request: RequestStart, decision: ServedDecision | None = None) -> None:
        if "begin" in self.stalled:
            await stalled_query()
        await super().begin(request, decision)

    async def reserve(
        self, request: RequestStart, *, ordinal: int, amount_usd: Decimal, expires_at: datetime
    ) -> Reservation:
        self.reservations += 1
        if "reserve" in self.stalled:
            await stalled_query()
        return await super().reserve(
            request, ordinal=ordinal, amount_usd=amount_usd, expires_at=expires_at
        )

    async def record_attempt(self, attempt: AttemptRecord, reservation: Reservation | None) -> None:
        if "record_attempt" in self.stalled:
            await stalled_query()
        await super().record_attempt(attempt, reservation)

    async def finish(
        self, request: RequestStart, end: RequestEnd, last: LastAttempt | None = None
    ) -> None:
        self.closes += 1
        if "finish" in self.stalled:
            await stalled_query()
        await super().finish(request, end, last)


def timed(call: Callable[[], Any]) -> tuple[Any, float]:
    started = time.monotonic()
    result = call()
    return result, time.monotonic() - started


def test_a_stalled_database_delays_a_served_response_by_one_timeout_at_most(
    gateway: GatewayFactory,
) -> None:
    """The database stops while the upstream works: the attempt and the request's outcome
    are one write, tried once, so the answer waits one timeout."""
    ledger = StalledLedger("finish")
    client = gateway(
        Upstream(**{"model-a": ok}),
        catalog=two_deployments(),
        routing=resilient(),
        metering=ledger,
        routing_state_timeout_seconds=STATE_TIMEOUT,
    )

    response, elapsed = timed(
        lambda: client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)
    )

    assert response.status_code == 200
    assert elapsed < STATE_TIMEOUT + MARGIN
    assert ledger.closes == 1
    assert ledger.only.attempts == []
    assert ledger.only.end is None  # left in progress, as for any request the database lost


def test_a_stalled_database_delays_the_end_of_a_stream_by_one_timeout_at_most(
    gateway: GatewayFactory,
) -> None:
    ledger = StalledLedger("finish")
    client = gateway(
        Upstream(**{"model-a": streaming_ok}),
        catalog=two_deployments(),
        routing=resilient(),
        metering=ledger,
        routing_state_timeout_seconds=STATE_TIMEOUT,
    )

    response, elapsed = timed(
        lambda: client.post("/v1/chat/completions", json=stream_body(), headers=AUTH)
    )

    assert response.status_code == 200
    assert sse_events(response.content)[-1] == "[DONE]"
    assert elapsed < STATE_TIMEOUT + MARGIN
    assert ledger.only.end is None


def test_after_a_database_timeout_a_request_does_not_wait_for_the_database_again(
    gateway: GatewayFactory,
) -> None:
    """The first attempt fails and its record times out; the fallback needs a budget
    reservation, which is refused at once rather than after another timeout."""
    ledger = StalledLedger("record_attempt")
    upstream = Upstream(**{"model-a": status(503), "model-b": ok})
    client = gateway(
        upstream,
        catalog=two_deployments(),
        routing=resilient(),
        metering=ledger,
        routing_state_timeout_seconds=STATE_TIMEOUT,
    )

    response, elapsed = timed(
        lambda: client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)
    )

    assert response.status_code == 503
    assert response.json()["error"]["retryable"] is True
    assert elapsed < STATE_TIMEOUT + MARGIN
    assert upstream.calls == ["model-a"]
    assert ledger.reservations == 1  # the first attempt's; the fallback's was not tried
    assert ledger.closes == 0


@pytest.mark.parametrize("call", ["begin", "reserve"])
def test_a_request_that_cannot_be_recorded_is_refused_within_one_timeout(
    gateway: GatewayFactory, call: str
) -> None:
    ledger = StalledLedger(call)
    upstream = Upstream(**{"model-a": ok})
    client = gateway(
        upstream,
        catalog=two_deployments(),
        routing=resilient(),
        metering=ledger,
        routing_state_timeout_seconds=STATE_TIMEOUT,
    )

    response, elapsed = timed(
        lambda: client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)
    )

    assert response.status_code == 503
    assert response.json()["error"]["retryable"] is True
    assert elapsed < STATE_TIMEOUT + MARGIN
    assert upstream.calls == []


class StalledRouting(FakeRoutingStore):
    """Routing state in a database that has stopped answering."""

    async def snapshot(
        self, project_id: uuid.UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        await stalled_query()


def test_a_request_whose_routing_state_stalls_is_refused_within_its_timeout(
    gateway: GatewayFactory,
) -> None:
    upstream = Upstream(**{"model-a": ok})
    routing = StalledRouting(resilient().default)
    client = gateway(
        upstream,
        catalog=two_deployments(),
        routing=routing,
        routing_state_timeout_seconds=STATE_TIMEOUT,
    )

    response, elapsed = timed(
        lambda: client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)
    )

    assert response.status_code == 503
    assert elapsed < STATE_TIMEOUT + MARGIN
    assert upstream.calls == []


# --- budgets --------------------------------------------------------------------------


def test_a_request_the_budget_cannot_cover_is_refused_without_an_upstream_call(
    gateway: GatewayFactory,
) -> None:
    ledger = RecordingLedger(budget_usd=RESERVATION / 2)
    upstream = Upstream(**{"model-a": ok, "model-b": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(), metering=ledger)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 429
    error = response.json()["error"]
    assert (error["code"], error["retryable"]) == ("BUDGET_EXCEEDED", False)
    assert upstream.calls == []
    assert [(a.outcome, a.error_type) for a in ledger.only.attempts] == [
        ("skipped", "BUDGET_INSUFFICIENT"),
        ("skipped", "BUDGET_INSUFFICIENT"),
    ]
    end = ledger.only.end
    assert end is not None
    assert (end.status, end.error_code) == (RequestStatus.REJECTED, "BUDGET_EXCEEDED")


def test_an_exhausted_budget_is_a_routing_constraint(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    routing = resilient()
    routing.budget_remaining_usd = Decimal(0)
    upstream = Upstream(**{"model-a": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=routing)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "BUDGET_EXCEEDED"
    assert upstream.calls == []
    end = ledger.only.end
    assert end is not None
    assert end.status is RequestStatus.REJECTED


@pytest.mark.parametrize("model", ["tenax/auto", "a"])
@pytest.mark.parametrize("limit", [None, 100])
def test_the_reservation_covers_the_output_the_provider_is_allowed(
    gateway: GatewayFactory, model: str, limit: int | None
) -> None:
    """Otherwise a long answer spends more of a hard budget than was held for it."""
    ledger = RecordingLedger(budget_usd=Decimal(1))
    seen: list[tuple[int, Decimal]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        held = sum(ledger.holds.values(), Decimal(0))
        seen.append((json.loads(request.content)["max_tokens"], held))
        return ok(request)

    client = gateway(
        Upstream(**{"model-a": answer}),
        catalog=two_deployments(),
        routing=resilient(),
        metering=ledger,
    )
    body = {k: v for k, v in REQUEST.items() if k != "max_tokens"} | {"model": model}
    if limit is not None:
        body["max_tokens"] = limit

    response = client.post("/v1/chat/completions", json=body, headers=AUTH)

    assert response.status_code == 200
    sent = limit or 1024  # the policy's max_output_tokens_bound
    inputs = estimate_input_tokens(len("Say hello.")).tokens
    assert seen == [(sent, cost_usd(TEST_RATE, input_tokens=inputs, output_tokens=sent))]


def test_reservations_are_settled_at_the_real_cost(gateway: GatewayFactory) -> None:
    ledger = RecordingLedger(budget_usd=Decimal(1))
    upstream = Upstream(**{"model-a": ok})
    client = gateway(upstream, catalog=two_deployments(), routing=resilient(), metering=ledger)

    response = client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)

    assert response.status_code == 200
    assert ledger.reserved == 0
    assert ledger.spent == cost_usd(TEST_RATE, input_tokens=3, output_tokens=4)
    assert list(ledger.settled.values()) == [ledger.spent]


async def test_concurrent_requests_never_overspend_a_hard_budget(
    running_app: Callable[..., Any], tmp_path: Path
) -> None:
    # Patient about the database: this is about concurrent reservations, and SQLite, which
    # serializes the twelve writers, can be slow enough on a busy machine to be refused (503).
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'spend.sqlite').as_posix()}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
        await connection.execute(
            sa.insert(budget_accounts).values(
                id=uuid.uuid4(),
                org_id=ORG_ID,
                project_id=PROJECT_ID,
                period="daily",
                limit_usd=RESERVATION * 4 + RESERVATION / 2,  # room for four reservations
                currency="USD",
                limit_mode="hard",
            )
        )
    # No answer until the other eight are refused, so every request reserves before the first
    # one settles. If more than four get in, the wait runs out and the counts below say so.
    refused = 0
    all_refused = asyncio.Event()

    async def answer_after_the_refusals(request: httpx2.Request) -> httpx2.Response:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(all_refused.wait(), timeout=10)
        return ok(request)

    upstream = Upstream(**{"model-a": answer_after_the_refusals})
    app: FastAPI = await running_app(
        upstream,
        catalog=two_deployments(),
        routing=resilient(aliases=("a",), fallback=False),
        metering=SqlLedger(engine),
        routing_state_timeout_seconds=30,
    )

    async def send(client: httpx2.AsyncClient) -> httpx2.Response:
        nonlocal refused
        response = await client.post("/v1/chat/completions", json=REQUEST, headers=AUTH)
        refused += response.status_code != 200
        if refused == 8:
            all_refused.set()
        return response

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://gw.test"
    ) as client:
        responses = await asyncio.gather(*(send(client) for _ in range(12)))

    codes = sorted(r.status_code for r in responses)
    async with engine.connect() as connection:
        period = (await connection.execute(sa.select(budget_periods))).one()
        rows = (await connection.execute(sa.select(inference_requests.c.status))).scalars().all()
    await engine.dispose()

    assert codes.count(200) == 4
    assert codes.count(429) == 8
    assert all(
        r.json()["error"]["code"] == "BUDGET_EXCEEDED" for r in responses if r.status_code == 429
    )
    limit = RESERVATION * 4 + RESERVATION / 2
    assert Decimal(str(period.spent_usd)) + Decimal(str(period.reserved_usd)) <= limit
    assert Decimal(str(period.reserved_usd)) == 0  # every hold settled
    assert sorted(rows) == ["rejected"] * 8 + ["succeeded"] * 4
    assert len(upstream.calls) == 4
