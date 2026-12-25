"""Live shadow (ADR 0048): an approved extra call, off the response path, that never
sends content where the policy in force would not and never spends past its limit."""

import asyncio
import dataclasses
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth.tables import metadata
from app.metering.ledger import RequestStatus
from app.routing.live_shadow import (
    LiveShadowItem,
    LiveShadowRecord,
    ServedRoute,
    SqlLiveShadowStore,
    is_sampled,
)
from app.routing.snapshot import LiveShadowApproval, RoutingSnapshot
from app.routing.tables import live_shadow_days, live_shadow_results
from tests.conftest import (
    ORG_ID,
    PROJECT_ID,
    UPSTREAM_COMPLETION,
    USAGE_CHUNK,
    VALID_REQUEST,
    FakeRoutingStore,
    GatewayFactory,
    LedgerRequest,
    RecordingLedger,
    RecordingLiveShadowStore,
    UpstreamLog,
    deployment_id_for,
    event_stream_response,
    loaded,
    policy_document,
    sse_event,
    upstream_ok,
    wait_until,
)
from tests.test_routing import catalog, cheapest, fastest, post, routing

CONFIG_ID = uuid.UUID(int=0x5AD0)
HOSTS = "cheap.test,fast.test"


def approval(percent: int = 100, limit: str = "1.00") -> LiveShadowApproval:
    # A real approval covers at most 50 percent; 100 makes every request a sample here.
    return LiveShadowApproval(CONFIG_ID, percent, Decimal(limit))


def shadowed(served: Any = None, shadow: Any = None, **kwargs: Any) -> FakeRoutingStore:
    kwargs.setdefault("live_shadow", approval())
    return FakeRoutingStore(served or cheapest(), shadow=shadow or fastest(), **kwargs)


def build(gateway: GatewayFactory, upstream: Any, store: FakeRoutingStore, **kw: Any) -> TestClient:
    kw.setdefault("upstream_allowed_hosts", HOSTS)
    kw.setdefault("live_shadow_allowed_hosts", HOSTS)
    kw.setdefault("catalog", catalog())
    return gateway(upstream, routing=store, **kw)


def calls_to(upstream: UpstreamLog, host: str) -> list[httpx2.Request]:
    return [request for request in upstream.requests if request.url.host == host]


def shadow_rows(ledger: RecordingLedger) -> list[LedgerRequest]:
    return [row for row in ledger.requests.values() if row.start.origin == "shadow"]


# --- the call ---------------------------------------------------------------------------


def test_a_sampled_request_is_also_sent_to_the_shadow_choice(
    gateway: GatewayFactory, ledger: RecordingLedger, live_shadow_store: RecordingLiveShadowStore
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = build(gateway, upstream, shadowed())

    response = post(client)

    assert response.status_code == 200
    assert response.headers["x-tenax-policy-version"] == "test-policy@1"  # the served one
    wait_until(lambda: len(live_shadow_store.records) == 1)
    (record,) = live_shadow_store.records
    assert record.outcome == "succeeded"
    assert record.request_id == response.headers["x-tenax-request-id"]
    assert (record.served.alias, record.shadow_alias) == ("cheap", "fast")
    assert record.served.succeeded is True
    assert record.served.latency_ms is not None
    assert record.shadow_latency_ms is not None
    assert record.answers_match is True  # the test upstream always says the same
    assert record.config_id == CONFIG_ID
    assert len(calls_to(upstream, "cheap.test")) == 1
    assert len(calls_to(upstream, "fast.test")) == 1

    (row,) = shadow_rows(ledger)
    assert row.start.request_id == record.shadow_request_id != record.request_id
    assert (row.start.key_id, row.start.requested_model) == (None, "shadow/live")
    assert row.end is not None
    assert row.end.status is RequestStatus.SUCCEEDED
    assert row.end.served_alias == "fast"
    assert len(ledger.decisions) == 1  # the application's request alone has a decision


def test_the_day_is_charged_the_bound_and_settled_to_the_cost(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    post(build(gateway, UpstreamLog(upstream_ok), shadowed()))

    wait_until(lambda: len(live_shadow_store.records) == 1)
    cost = live_shadow_store.records[0].shadow_cost_usd
    assert cost is not None
    assert Decimal(0) < cost < live_shadow_store.charges[0]
    assert live_shadow_store.spent == cost
    assert live_shadow_store.calls == 1


@pytest.mark.parametrize("stream", [False, True])
def test_the_calls_attempt_is_recorded_and_its_budget_hold_settled(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore, stream: bool
) -> None:
    """The attempt that ends a call is written with its outcome (ADR 0045), not before it."""
    chunk = {**USAGE_CHUNK, "choices": [{"index": 0, "delta": {"content": "hi"}}], "usage": None}
    body = sse_event(chunk) + sse_event(USAGE_CHUNK) + sse_event("[DONE]")
    upstream = UpstreamLog((lambda _r: event_stream_response(body)) if stream else upstream_ok)
    ledger = RecordingLedger(budget_usd=Decimal("1"))
    # The snapshot says there was no budget: one set since then must hold all the same.
    store = shadowed(budgeted=False)

    post(build(gateway, upstream, store, metering=ledger), {**VALID_REQUEST, "stream": stream})

    wait_until(lambda: len(live_shadow_store.records) == 1)
    (row,) = shadow_rows(ledger)
    (attempt,) = row.attempts
    assert (attempt.alias, attempt.outcome) == ("fast", "succeeded")
    assert attempt.cost is not None
    assert row.end is not None
    assert row.end.cost_usd == attempt.cost.amount_usd == ledger.spent
    assert (ledger.holds, ledger.reserved) == ({}, Decimal(0))


def test_different_answers_are_recorded_as_different(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    def answer(request: httpx2.Request) -> httpx2.Response:
        body = {**UPSTREAM_COMPLETION}
        if request.url.host == "fast.test":
            message = {"role": "assistant", "content": "something else"}
            body["choices"] = [{"index": 0, "message": message, "finish_reason": "stop"}]
        return httpx2.Response(200, json=body)

    response = post(build(gateway, UpstreamLog(answer), shadowed()))

    assert response.json()["choices"][0]["message"]["content"] == "hello from the upstream"
    wait_until(lambda: len(live_shadow_store.records) == 1)
    assert live_shadow_store.records[0].answers_match is False


def test_nothing_recorded_holds_content(
    gateway: GatewayFactory,
    live_shadow_store: RecordingLiveShadowStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = build(gateway, UpstreamLog(upstream_ok), shadowed())
    secret = "the caller's private words"

    post(client, {**VALID_REQUEST, "messages": [{"role": "user", "content": secret}]})

    wait_until(lambda: len(live_shadow_store.records) == 1)
    stored = repr(live_shadow_store.records)
    assert secret not in stored + caplog.text
    assert "hello from the upstream" not in stored + caplog.text


def test_a_stream_is_compared_on_its_first_chunk_and_not_on_its_text(
    gateway: GatewayFactory, ledger: RecordingLedger, live_shadow_store: RecordingLiveShadowStore
) -> None:
    chunk = {**USAGE_CHUNK, "choices": [{"index": 0, "delta": {"content": "hi"}}], "usage": None}
    body = sse_event(chunk) + sse_event(USAGE_CHUNK) + sse_event("[DONE]")
    client = build(gateway, UpstreamLog(lambda _r: event_stream_response(body)), shadowed())

    response = post(client, {**VALID_REQUEST, "stream": True})

    assert response.text.rstrip().endswith("data: [DONE]")
    wait_until(lambda: len(live_shadow_store.records) == 1)
    (record,) = live_shadow_store.records
    assert (record.outcome, record.streamed) == ("succeeded", True)
    assert record.shadow_latency_ms is not None
    assert record.answers_match is None
    assert shadow_rows(ledger)[0].start.streamed is True


def test_the_caller_never_waits_for_the_shadow_call(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    async def slow_shadow(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "fast.test":
            await asyncio.sleep(0.6)
        return upstream_ok(request)

    client = build(gateway, slow_shadow, shadowed())

    started = time.monotonic()
    assert post(client).status_code == 200

    assert time.monotonic() - started < 0.5
    assert live_shadow_store.records == []
    wait_until(lambda: len(live_shadow_store.records) == 1)


# --- failures, on either side -----------------------------------------------------------


def test_a_failed_shadow_call_is_tried_once_and_disturbs_nothing(
    gateway: GatewayFactory, ledger: RecordingLedger, live_shadow_store: RecordingLiveShadowStore
) -> None:
    def broken(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500) if request.url.host == "fast.test" else upstream_ok(request)

    upstream = UpstreamLog(broken)

    assert post(build(gateway, upstream, shadowed())).status_code == 200

    wait_until(lambda: len(live_shadow_store.records) == 1)
    (record,) = live_shadow_store.records
    assert record.outcome == "failed"
    assert record.reason is not None
    assert record.answers_match is None
    assert len(calls_to(upstream, "fast.test")) == 1
    (row,) = shadow_rows(ledger)
    assert row.end is not None
    assert row.end.status is RequestStatus.FAILED


def test_a_failed_served_request_is_compared_too(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    # Leaving these out would hide every failure the shadow route would have avoided.
    def broken(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500) if request.url.host == "cheap.test" else upstream_ok(request)

    assert post(build(gateway, UpstreamLog(broken), shadowed())).status_code >= 500

    wait_until(lambda: len(live_shadow_store.records) == 1)
    (record,) = live_shadow_store.records
    assert (record.served.succeeded, record.outcome) == (False, "succeeded")
    assert record.served.alias == "cheap"


# --- when no call is made ---------------------------------------------------------------


def never_called(
    gateway: GatewayFactory, store: RecordingLiveShadowStore, routing_store: Any, **kw: Any
) -> LiveShadowRecord:
    upstream = UpstreamLog(upstream_ok)
    assert post(build(gateway, upstream, routing_store, **kw)).status_code == 200
    wait_until(lambda: len(store.records) == 1)
    assert calls_to(upstream, "fast.test") == []
    (record,) = store.records
    assert record.outcome == "skipped"
    assert record.shadow_cost_usd is None
    assert store.spent == 0
    assert store.calls == 0
    return record


@pytest.mark.parametrize(
    "constraints",
    [
        {"provider_allowlist": ["mock"]},
        {"provider_allowlist": ["mock"], "allowed_regions": ["eu-west-1"]},
    ],
)
def test_the_served_policys_constraints_hold_for_the_shadow_call(
    gateway: GatewayFactory,
    live_shadow_store: RecordingLiveShadowStore,
    ledger: RecordingLedger,
    constraints: dict[str, Any],
) -> None:
    # The shadow policy allows the fast deployment's provider and region; the policy in
    # force does not, so this request's content must not go there.
    base = {
        "max_estimated_request_cost_usd": "1.00",
        "deadline_ms": 25000,
        "unknown_price_behavior": "reject",
        "quality_gates": [],
    }
    served = policy_document(
        ["cheap", "fast"],
        routing=routing("lowest_estimated_cost", ["cheap", "fast"]),
        constraints={**base, **constraints},
    )
    shadow = policy_document(
        ["cheap", "fast"],
        name="fastest",
        routing=routing("lowest_predicted_latency", ["cheap", "fast"]),
        constraints={**base, "provider_allowlist": []},
    )
    state = catalog()
    elsewhere = dataclasses.replace(state.candidates["fast"], provider="elsewhere", region="us")
    allowed = dataclasses.replace(
        state.candidates["cheap"], region="eu-west-1", region_verified=True
    )
    state = dataclasses.replace(state, candidates={"cheap": allowed, "fast": elsewhere})

    record = never_called(gateway, live_shadow_store, shadowed(served, shadow), catalog=state)

    assert record.reason == "NOT_PERMITTED"
    assert shadow_rows(ledger) == []


def test_a_model_outside_the_served_pool_can_be_tried(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    only_cheap = policy_document(["cheap"], routing=routing("lowest_estimated_cost", ["cheap"]))

    post(build(gateway, UpstreamLog(upstream_ok), shadowed(only_cheap)))

    wait_until(lambda: len(live_shadow_store.records) == 1)
    assert live_shadow_store.records[0].outcome == "succeeded"


@pytest.mark.parametrize("hosts", ["", "cheap.test", "not-an-upstream.test"])
def test_the_operator_must_have_listed_the_host(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore, hosts: str
) -> None:
    record = never_called(gateway, live_shadow_store, shadowed(), live_shadow_allowed_hosts=hosts)

    assert record.reason == "HOST_NOT_ALLOWED"


def test_the_daily_limit_stops_the_calls(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    store = shadowed(live_shadow=approval(limit="0.000001"))

    record = never_called(gateway, live_shadow_store, store)

    assert record.reason == "DAILY_LIMIT"


def test_a_project_budget_refuses_the_shadow_call_and_gives_the_day_back(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    # Enough for the cheap route's bound, not for the fast one's as well.
    budget = RecordingLedger(budget_usd=Decimal("0.0005"))

    record = never_called(gateway, live_shadow_store, shadowed(), metering=budget)

    assert record.reason == "BUDGET_INSUFFICIENT"
    assert record.shadow_request_id is not None  # refused after its ledger row was opened


@pytest.mark.parametrize(
    "store",
    [
        shadowed(live_shadow=None),
        shadowed(live_shadow=approval(percent=0)),
        shadowed(shadow=cheapest()),
        FakeRoutingStore(cheapest(), live_shadow=approval()),
    ],
    ids=["not approved", "not sampled", "same route", "no shadow policy"],
)
def test_no_call_and_no_record(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore, store: FakeRoutingStore
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = build(gateway, upstream, store)

    assert post(client).status_code == 200

    client.portal.call(client.app.state.live_shadow.drain)  # type: ignore[attr-defined,call-arg,union-attr]
    assert len(upstream.requests) == 1
    assert live_shadow_store.records == []


def test_a_request_that_names_its_deployment_is_never_sampled(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = build(gateway, upstream, shadowed())

    assert post(client, {**VALID_REQUEST, "model": "cheap"}).status_code == 200

    client.portal.call(client.app.state.live_shadow.drain)  # type: ignore[attr-defined,call-arg,union-attr]
    assert len(upstream.requests) == 1
    assert live_shadow_store.records == []


def test_a_full_queue_drops_samples_and_never_requests(
    gateway: GatewayFactory, live_shadow_store: RecordingLiveShadowStore
) -> None:
    async def stuck_shadow(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "fast.test":
            await asyncio.sleep(30)
        return upstream_ok(request)

    client = build(gateway, stuck_shadow, shadowed())

    # Two in the workers, 32 queued, the rest dropped.
    assert {post(client).status_code for _ in range(40)} == {200}

    text = client.app.state.metrics.live_shadow.labels(outcome="dropped")  # type: ignore[attr-defined]
    assert text._value.get() >= 40 - 34


# --- the store --------------------------------------------------------------------------


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'live.sqlite').as_posix()}")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    yield created
    await created.dispose()


def item(limit: str = "1.00", request_id: str = "req_1") -> LiveShadowItem:
    served, shadow = loaded(cheapest()), loaded(fastest())
    given = approval(limit=limit)
    snapshot = RoutingSnapshot(
        catalog=catalog(),
        served=served,
        shadow=shadow,
        evaluation_sets={},
        quality_results=(),
        live_shadow=given,
    )
    return LiveShadowItem(
        request_id=request_id,
        org_id=ORG_ID,
        project_id=PROJECT_ID,
        approval=given,
        snapshot=snapshot,
        served_policy=served,
        shadow_policy=shadow,
        features=None,  # type: ignore[arg-type]
        chat=None,  # type: ignore[arg-type]
        served=ServedRoute("cheap", deployment_id_for("cheap"), True, 12, Decimal("0.1"), False),
        queued_at=0.0,
    )


TODAY = date(2026, 12, 22)


async def day_of(engine: AsyncEngine, day: date = TODAY) -> tuple[Decimal, int]:
    async with engine.connect() as connection:
        row = (
            await connection.execute(
                sa.select(live_shadow_days).where(live_shadow_days.c.day == day)
            )
        ).one()
    return Decimal(row.spent_usd), row.calls


@pytest.mark.anyio
async def test_a_day_never_passes_its_limit_and_starts_again_the_next(engine: AsyncEngine) -> None:
    store = SqlLiveShadowStore(engine)
    sample = item(limit="1.00")

    assert await store.charge(sample, day=TODAY, amount_usd=Decimal("0.6")) is True
    assert await store.charge(sample, day=TODAY, amount_usd=Decimal("0.6")) is False
    assert await store.charge(sample, day=TODAY, amount_usd=Decimal("0.4")) is True
    assert await day_of(engine) == (Decimal("1.0"), 2)

    tomorrow = TODAY + timedelta(days=1)
    assert await store.charge(sample, day=tomorrow, amount_usd=Decimal("0.6")) is True


@pytest.mark.anyio
async def test_settling_replaces_the_bound_with_the_cost(engine: AsyncEngine) -> None:
    store = SqlLiveShadowStore(engine)
    sample, bound = item(), Decimal("0.5")

    await store.charge(sample, day=TODAY, amount_usd=bound)
    await store.settle(sample, day=TODAY, charged_usd=bound, cost_usd=Decimal("0.125"))
    assert await day_of(engine) == (Decimal("0.125"), 1)

    await store.charge(sample, day=TODAY, amount_usd=bound)
    await store.settle(sample, day=TODAY, charged_usd=bound, cost_usd=None)
    assert await day_of(engine) == (Decimal("0.125"), 1)  # nothing was sent


@pytest.mark.anyio
async def test_a_result_is_stored_with_both_routes(engine: AsyncEngine) -> None:
    sample = item()
    before = datetime.now(UTC)

    await SqlLiveShadowStore(engine).record(
        LiveShadowRecord(
            org_id=ORG_ID,
            project_id=PROJECT_ID,
            config_id=CONFIG_ID,
            policy_version_id=sample.shadow_policy.ref.version_id,
            request_id="req_1",
            task_class="general",
            streamed=False,
            outcome="succeeded",
            served=sample.served,
            shadow_request_id="req_2",
            shadow_alias="fast",
            shadow_deployment_id=deployment_id_for("fast"),
            shadow_latency_ms=34,
            shadow_cost_usd=Decimal("0.2"),
            shadow_cost_uncertain=True,
            answers_match=False,
        )
    )

    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(live_shadow_results))).one()
    assert (row.served_alias, row.served_latency_ms, row.served_cost_uncertain) == (
        "cheap",
        12,
        False,
    )
    assert (row.shadow_alias, row.shadow_latency_ms, row.shadow_cost_uncertain) == (
        "fast",
        34,
        True,
    )
    assert row.answers_match is False
    assert row.created_at.replace(tzinfo=UTC) >= before


# --- sampling ---------------------------------------------------------------------------


def test_the_sample_is_close_to_its_share_and_repeatable() -> None:
    snapshot = dataclasses.replace(item().snapshot, live_shadow=approval(percent=10))
    ids = [f"req_{n}" for n in range(5000)]

    chosen = [request_id for request_id in ids if is_sampled(snapshot, request_id)]

    assert 0.08 < len(chosen) / len(ids) < 0.12
    assert chosen == [request_id for request_id in ids if is_sampled(snapshot, request_id)]
