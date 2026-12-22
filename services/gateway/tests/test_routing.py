"""The gateway under AdaptiveRouter: who is chosen, why, and what is recorded.

The engine itself is tested in packages/adaptive_router. These tests are about the
integration: the right policy is in force, its evidence reaches the engine, the
decision is honoured, refusals are explained, and recording never touches the
response.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
from adaptive_router import EvaluationSetInfo, LatencyPrior, RateCard, TokenStat, assign_arm
from fastapi.testclient import TestClient

from app.providers.base import Capabilities
from app.routing.snapshot import OutputStatsRecord, QualityRecord
from tests.conftest import (
    AUTH,
    ORG_ID,
    PROJECT_ID,
    VALID_REQUEST,
    FakeRoutingStore,
    GatewayFactory,
    RecordingLedger,
    RecordingLiveShadowStore,
    RecordingWriter,
    UpstreamLog,
    candidate_for,
    catalog_of,
    deployment_id_for,
    make_deployment,
    policy_document,
    upstream_ok,
    wait_until,
)

PATH = "/v1/chat/completions"

OUTPUT = {
    "source": "rolling_average",
    "min_samples": 5,
    "default_output_tokens": 100,
    "max_output_tokens_bound": 1024,
}


def routing(strategy: str, aliases: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "strategy": strategy,
        "allowed_model_aliases": aliases,
        "output_token_estimate": OUTPUT,
        **extra,
    }


def rate(input_per_million: str, output_per_million: str) -> RateCard:
    return RateCard(
        "USD", Decimal(input_per_million), Decimal(output_per_million), "admin_declared", False
    )


def prior(ttfb_ms: int, per_token: str) -> LatencyPrior:
    return LatencyPrior(ttfb_ms, Decimal(per_token), "admin_declared", False)


def catalog(*, fast_capabilities: Capabilities | None = None, **fast_overrides: Any) -> Any:
    """``cheap`` is cheap and slow; ``fast`` is dear and quick."""
    cheap = make_deployment("cheap", model="cheap-model", base_url="http://cheap.test")
    fast = make_deployment(
        "fast",
        model="fast-model",
        base_url="http://fast.test",
        **({"capabilities": fast_capabilities} if fast_capabilities else {}),
    )
    fast_profile: dict[str, Any] = {
        "rate_card": rate("0.50", "2.00"),
        "latency": prior(150, "3"),
        **fast_overrides,
    }
    return catalog_of(
        cheap,
        fast,
        candidates={
            "cheap": candidate_for(cheap, rate_card=rate("0.05", "0.20"), latency=prior(900, "20")),
            "fast": candidate_for(fast, **fast_profile),
        },
    )


def cheapest() -> Any:
    return policy_document(
        ["cheap", "fast"], routing=routing("lowest_estimated_cost", ["cheap", "fast"])
    )


def fastest() -> Any:
    return policy_document(
        ["cheap", "fast"],
        name="fastest",
        routing=routing("lowest_predicted_latency", ["cheap", "fast"]),
    )


def post(client: TestClient, body: dict[str, Any] | None = None, **kwargs: Any) -> httpx2.Response:
    headers = {**AUTH, **kwargs.pop("headers", {})}
    return client.post(
        PATH, json=VALID_REQUEST if body is None else body, headers=headers, **kwargs
    )


def host_of(upstream: UpstreamLog) -> str:
    assert len(upstream.requests) == 1
    return upstream.requests[0].url.host


def error_of(response: httpx2.Response, *, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error: dict[str, Any] = response.json()["error"]
    assert error["code"] == code
    return error


# --- the policy decides ---------------------------------------------------------------


def test_the_strategy_in_the_policy_decides_who_is_called(gateway: GatewayFactory) -> None:
    for policy, expected in ((cheapest(), "cheap.test"), (fastest(), "fast.test")):
        upstream = UpstreamLog(upstream_ok)
        client = gateway(upstream, catalog=catalog(), routing=FakeRoutingStore(policy))

        assert post(client).status_code == 200

        assert host_of(upstream) == expected


def test_a_task_class_name_is_routed_like_auto(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    store = FakeRoutingStore(cheapest())
    client = gateway(upstream, catalog=catalog(), routing=store)

    assert post(client, {**VALID_REQUEST, "model": "tenax/classify"}).status_code == 200

    assert host_of(upstream) == "cheap.test"
    assert store.requests == [(PROJECT_ID, None, "classify")]


def test_the_policy_header_selects_one_of_the_projects_policies(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    store = FakeRoutingStore(cheapest(), named={"fastest": fastest()})
    client = gateway(upstream, catalog=catalog(), routing=store)

    response = post(client, headers={"x-tenax-policy": "fastest"})

    assert response.status_code == 200
    assert host_of(upstream) == "fast.test"
    assert response.headers["x-tenax-policy-version"] == "fastest@1"
    assert store.requests == [(PROJECT_ID, "fastest", "general")]


def test_without_a_header_the_projects_default_policy_applies(gateway: GatewayFactory) -> None:
    store = FakeRoutingStore(cheapest(), named={"fastest": fastest()})
    client = gateway(catalog=catalog(), routing=store)

    response = post(client)

    assert response.headers["x-tenax-policy-version"] == "test-policy@1"


# --- what the client can see ----------------------------------------------------------


def test_route_headers_are_opaque_unless_the_deployment_may_be_named(
    gateway: GatewayFactory,
) -> None:
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(cheapest()))

    response = post(client)

    assert response.headers["x-tenax-route-id"].startswith("rt_")
    assert len(response.headers["x-tenax-route-id"]) == 3 + 32
    assert response.headers["x-tenax-policy-version"] == "test-policy@1"
    assert "x-tenax-provider" not in response.headers
    assert "x-tenax-model" not in response.headers


def test_the_chosen_deployment_is_named_only_when_the_gateway_is_set_to(
    gateway: GatewayFactory,
) -> None:
    client = gateway(
        catalog=catalog(), routing=FakeRoutingStore(cheapest()), expose_route_details=True
    )

    response = post(client)

    assert response.headers["x-tenax-provider"] == "mock"
    assert response.headers["x-tenax-model"] == "cheap"


# --- recording ------------------------------------------------------------------------


def test_the_decision_is_recorded_with_its_explanation(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(cheapest()))

    response = post(client)

    assert len(ledger.decisions) == 1  # written with the request, before it was served
    record = ledger.decisions[0]
    assert record.request_id == response.headers["x-tenax-request-id"]
    assert f"rt_{record.route_id.hex}" == response.headers["x-tenax-route-id"]
    assert (record.org_id, record.project_id) == (ORG_ID, PROJECT_ID)
    assert record.selected_alias == "cheap"
    assert record.reason == "LOWEST_ESTIMATED_COST"
    assert record.strategy == "lowest_estimated_cost"
    explanation = record.explanation
    assert explanation["selected_deployment"] == "cheap"
    assert [c["deployment"] for c in explanation["candidates"]] == ["cheap", "fast"]
    assert explanation["policy"] == {"name": "test-policy", "version": 1}
    assert record.margin is not None
    assert record.margin["runner_up_deployment"] == "fast"
    # the request content is never part of a decision record
    assert "Say hello" not in str(explanation)


def test_a_weighted_decision_records_the_margin_and_what_would_flip_it(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    weighted = policy_document(
        ["cheap", "fast"],
        routing=routing(
            "weighted",
            ["cheap", "fast"],
            objective_weights={"cost": 0.4, "latency": 0.3, "reliability": 0.3, "quality": 0.0},
            normalization={
                "type": "fixed_bounds",
                "expected_cost_usd": {"min": 0.0, "max": 0.01},
                "expected_latency_ms": {"min": 100, "max": 15000},
                "reliability": {"min": 0.5, "max": 1.0},
                "quality": {"min": 0.0, "max": 1.0},
            },
            missing_quality="disable_weight",
        ),
    )
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(weighted))

    assert post(client).status_code == 200

    assert len(ledger.decisions) == 1  # written with the request, before it was served
    margin = ledger.decisions[0].margin
    assert margin is not None
    assert margin["score_margin"] >= 0
    assert {flip["objective"] for flip in margin["flip_conditions"]} >= {"cost", "latency"}


def test_a_request_is_never_failed_by_recording(
    gateway: GatewayFactory, writer: RecordingWriter
) -> None:
    writer.fail = True
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(cheapest()))

    response = post(client)

    assert response.status_code == 200
    wait_until(lambda: client.app.state.recorder.failed >= 1)  # type: ignore[attr-defined]


class StuckWriter(RecordingWriter):
    """A database that never answers (for the off-path telemetry)."""

    async def observe_output(self, observation: Any) -> None:
        await asyncio.sleep(3600)


def test_a_stuck_database_neither_delays_nor_fails_responses(
    key_store: Any, opener: Any, ledger: Any, redis_server: Any
) -> None:
    from app.main import create_app
    from app.settings import Settings
    from tests.conftest import fake_redis

    app = create_app(
        Settings(decision_queue_size=2, decision_flush_seconds=0.05),
        key_store=key_store,
        routing_store=FakeRoutingStore(cheapest(), catalog=catalog()),
        decision_writer=StuckWriter(),
        opener=opener,
        upstream_transport=httpx2.MockTransport(upstream_ok),
        redis_client=fake_redis(redis_server),
        ledger=ledger,
        live_shadow_store=RecordingLiveShadowStore(),
    )
    with TestClient(app) as client:
        statuses = [post(client).status_code for _ in range(6)]

        assert statuses == [200] * 6
        # one in the stuck writer, two queued, the rest shed
        assert app.state.recorder.dropped >= 3


# --- refusals are explained -----------------------------------------------------------


def test_nothing_eligible_is_a_422_that_says_why_and_costs_nothing(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    too_dear = policy_document(
        ["cheap", "fast"],
        routing=routing("lowest_estimated_cost", ["cheap", "fast"]),
        constraints={
            "max_estimated_request_cost_usd": "0.0000001",
            "deadline_ms": 25000,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
    )
    client = gateway(upstream, catalog=catalog(), routing=FakeRoutingStore(too_dear))

    response = post(client)

    error = error_of(response, status=422, code="NO_ELIGIBLE_DEPLOYMENT")
    assert error["retryable"] is False
    assert "test-policy" in error["message"]
    assert "cheap: COST_ABOVE_LIMIT" in error["message"]
    assert "fast: COST_ABOVE_LIMIT" in error["message"]
    assert upstream.requests == []
    # the refusal is a decision too
    assert len(ledger.decisions) == 1  # written with the request, before it was served
    assert ledger.decisions[0].selected_alias is None
    assert ledger.decisions[0].reason == "NO_ELIGIBLE_CANDIDATE"


def test_capabilities_are_hard_constraints_for_auto(gateway: GatewayFactory) -> None:
    # fast would win on latency, but cannot take a system message
    upstream = UpstreamLog(upstream_ok)
    no_system = Capabilities(chat=True, streaming=True, system_messages=False)
    client = gateway(
        upstream, catalog=catalog(fast_capabilities=no_system), routing=FakeRoutingStore(fastest())
    )
    body = {
        "model": "tenax/auto",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hi"},
        ],
    }

    assert post(client, body).status_code == 200

    assert host_of(upstream) == "cheap.test"


def test_a_deployment_with_no_price_is_never_chosen_by_auto(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(
        upstream,
        catalog=catalog(rate_card=None),  # fast has no price
        routing=FakeRoutingStore(fastest()),
    )

    response = post(client)

    assert response.status_code == 200
    assert host_of(upstream) == "cheap.test"  # fastest policy, but fast cannot be priced


def test_no_policy_in_force_is_a_404_not_an_unrouted_call(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog(), routing=FakeRoutingStore(None))

    for model in ("tenax/auto", "cheap"):  # naming a deployment is still governed
        response = post(client, {**VALID_REQUEST, "model": model})
        error = error_of(response, status=404, code="POLICY_NOT_FOUND")
        assert "no default routing policy" in error["message"]

    assert upstream.requests == []


def test_routing_state_that_cannot_be_read_fails_closed(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    store = FakeRoutingStore(cheapest())
    client = gateway(upstream, catalog=catalog(), routing=store)
    store.fail = True

    response = post(client)

    error = error_of(response, status=503, code="INTERNAL_ERROR")
    assert error["retryable"] is True
    assert upstream.requests == []
    assert "database" not in response.text.lower()


# --- explicit aliases -----------------------------------------------------------------


def test_naming_a_deployment_calls_it_and_is_recorded_as_explicit(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, catalog=catalog(), routing=FakeRoutingStore(cheapest()))

    response = post(client, {**VALID_REQUEST, "model": "fast"})

    assert response.status_code == 200
    assert host_of(upstream) == "fast.test"  # the policy would have said cheap
    assert len(ledger.decisions) == 1  # written with the request, before it was served
    assert ledger.decisions[0].strategy == "explicit"
    assert ledger.decisions[0].reason == "EXPLICIT_ALIAS"


def test_a_capability_the_named_deployment_lacks_is_reported_as_such(
    gateway: GatewayFactory,
) -> None:
    upstream = UpstreamLog(upstream_ok)
    no_system = Capabilities(chat=True, streaming=True, system_messages=False)
    client = gateway(
        upstream, catalog=catalog(fast_capabilities=no_system), routing=FakeRoutingStore(cheapest())
    )
    body = {
        "model": "fast",
        "messages": [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}],
    }

    response = post(client, body)

    error = error_of(response, status=400, code="UNSUPPORTED_FEATURE")
    assert "system messages" in error["message"]
    assert upstream.requests == []


def test_the_policys_constraints_still_apply_to_a_named_deployment(
    gateway: GatewayFactory,
) -> None:
    upstream = UpstreamLog(upstream_ok)
    elsewhere = policy_document(
        ["cheap", "fast"],
        routing=routing("lowest_estimated_cost", ["cheap", "fast"]),
        constraints={
            "deadline_ms": 25000,
            "provider_allowlist": ["some-other-vendor"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
    )
    client = gateway(upstream, catalog=catalog(), routing=FakeRoutingStore(elsewhere))

    response = post(client, {**VALID_REQUEST, "model": "cheap"})

    error = error_of(response, status=422, code="NO_ELIGIBLE_DEPLOYMENT")
    assert "PROVIDER_NOT_ALLOWED" in error["message"]
    assert upstream.requests == []


# --- the quality gate -----------------------------------------------------------------


def _gated() -> Any:
    return policy_document(
        ["cheap", "fast"],
        routing=routing("lowest_estimated_cost", ["cheap", "fast"]),
        constraints={
            "deadline_ms": 25000,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [
                {
                    "task_class": "classify",
                    "evaluation_set": "tickets",
                    "min_pass_rate": "0.90",
                    "min_samples": 10,
                    "missing_evaluation": "reject",
                }
            ],
        },
    )


def _result(alias: str, pass_rate: str, *, set_version: int = 2) -> QualityRecord:
    return QualityRecord(
        evaluation_set="tickets",
        evaluation_set_version=set_version,
        deployment_id=deployment_id_for(alias),
        capability_version=1,
        sample_count=50,
        pass_rate=Decimal(pass_rate),
        evaluated_at=datetime(2026, 10, 1, tzinfo=UTC),
    )


TICKETS = {"tickets": EvaluationSetInfo("tickets", 2, "classify", "exact_match")}


def test_the_quality_gate_removes_what_has_not_passed(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    store = FakeRoutingStore(
        _gated(),
        evaluation_sets=TICKETS,
        quality_results=[_result("cheap", "0.80"), _result("fast", "0.95")],
    )
    client = gateway(upstream, catalog=catalog(), routing=store)

    # cheapest overall, but it failed the bar for classification
    assert post(client, {**VALID_REQUEST, "model": "tenax/classify"}).status_code == 200
    assert host_of(upstream) == "fast.test"

    # the gate is for classification only
    upstream.requests.clear()
    assert post(client, {**VALID_REQUEST, "model": "tenax/general"}).status_code == 200
    assert host_of(upstream) == "cheap.test"


def test_results_for_an_older_evaluation_set_are_stale_and_say_so(
    gateway: GatewayFactory,
) -> None:
    store = FakeRoutingStore(
        _gated(),
        evaluation_sets=TICKETS,
        quality_results=[
            _result("cheap", "0.99", set_version=1),
            _result("fast", "0.99", set_version=1),
        ],
    )
    client = gateway(catalog=catalog(), routing=store)

    response = post(client, {**VALID_REQUEST, "model": "tenax/classify"})

    error = error_of(response, status=422, code="NO_ELIGIBLE_DEPLOYMENT")
    assert "QUALITY_EVALUATION_STALE" in error["message"]


# --- estimates ------------------------------------------------------------------------


def test_observed_output_lengths_reach_the_estimate(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    stats = OutputStatsRecord(
        by_deployment={deployment_id_for("cheap"): TokenStat(sample_count=40, average=700.0)}
    )
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(cheapest(), output_stats=stats))

    assert post(client).status_code == 200

    assert len(ledger.decisions) == 1  # written with the request, before it was served
    by_alias = {c["deployment"]: c for c in ledger.decisions[0].explanation["candidates"]}
    assert by_alias["cheap"]["output_tokens"] == {
        "tokens": 700,
        "source": "deployment_rolling_average",
    }
    assert by_alias["fast"]["output_tokens"]["source"] == "policy_default"


def test_completed_requests_with_reported_usage_feed_the_rolling_average(
    gateway: GatewayFactory, writer: RecordingWriter
) -> None:
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(cheapest()))

    assert post(client, {**VALID_REQUEST, "model": "tenax/classify"}).status_code == 200

    wait_until(lambda: len(writer.observations) == 1)
    observation = writer.observations[0]
    assert (observation.project_id, observation.task_class, observation.deployment_id) == (
        PROJECT_ID,
        "classify",
        deployment_id_for("cheap"),
    )
    assert observation.output_tokens == 4  # UPSTREAM_COMPLETION reports 4 completion tokens


def test_a_response_without_reported_usage_teaches_nothing(
    gateway: GatewayFactory, writer: RecordingWriter, ledger: RecordingLedger
) -> None:
    no_usage = {k: v for k, v in _completion().items() if k != "usage"}
    client = gateway(
        lambda _request: httpx2.Response(200, json=no_usage),
        catalog=catalog(),
        routing=FakeRoutingStore(cheapest()),
    )

    assert post(client).status_code == 200

    assert len(ledger.decisions) == 1  # written with the request, before it was served
    assert writer.observations == []


def _completion() -> dict[str, Any]:
    from tests.conftest import UPSTREAM_COMPLETION

    return dict(UPSTREAM_COMPLETION)


# --- observe mode ---------------------------------------------------------------------


def test_the_shadow_policy_is_evaluated_and_recorded_without_an_upstream_call(
    gateway: GatewayFactory, writer: RecordingWriter
) -> None:
    upstream = UpstreamLog(upstream_ok)
    store = FakeRoutingStore(cheapest(), shadow=fastest())
    client = gateway(upstream, catalog=catalog(), routing=store)

    response = post(client)

    assert response.status_code == 200
    assert host_of(upstream) == "cheap.test"  # the served route is untouched
    wait_until(lambda: len(writer.shadow) == 1)
    record = writer.shadow[0]
    assert record.request_id == response.headers["x-tenax-request-id"]
    assert record.would_select_alias == "fast"
    assert record.served_alias == "cheap"
    assert record.explanation["policy"] == {"name": "fastest", "version": 1}
    assert record.estimated_cost_usd is not None  # an estimate, never a measurement
    assert record.predicted_latency_ms is not None
    assert len(upstream.requests) == 1  # the shadow made no call


def test_a_named_deployment_has_no_routing_choice_to_compare(
    gateway: GatewayFactory, writer: RecordingWriter, ledger: RecordingLedger
) -> None:
    store = FakeRoutingStore(cheapest(), shadow=fastest())
    client = gateway(catalog=catalog(), routing=store)

    assert post(client, {**VALID_REQUEST, "model": "fast"}).status_code == 200

    assert len(ledger.decisions) == 1  # written with the request, before it was served
    assert writer.shadow == []


def test_a_shadow_policy_that_cannot_be_applied_never_disturbs_the_served_request(
    gateway: GatewayFactory, writer: RecordingWriter
) -> None:
    # The shadow pool names something the catalog does not have.
    broken = policy_document(
        ["ghost"], name="shadow-ghost", routing=routing("lowest_estimated_cost", ["ghost"])
    )
    store = FakeRoutingStore(cheapest(), shadow=broken)
    client = gateway(catalog=catalog(), routing=store)

    response = post(client)

    assert response.status_code == 200
    wait_until(lambda: len(writer.shadow) == 1)
    assert writer.shadow[0].would_select_alias is None  # nothing eligible, and it says so


# --- /v1/models -----------------------------------------------------------------------


def test_models_reports_what_some_routable_deployment_supports(gateway: GatewayFactory) -> None:
    streaming_only = Capabilities(chat=True, streaming=True)
    plain = Capabilities(chat=True)
    usage_but_unpriced = Capabilities(chat=True, stream_usage=True)
    a = make_deployment("a", capabilities=plain)
    b = make_deployment("b", capabilities=streaming_only)
    c = make_deployment("c", capabilities=usage_but_unpriced)
    chosen = catalog_of(a, b, c, candidates={"c": candidate_for(c, rate_card=None)})
    client = gateway(catalog=chosen, routing=FakeRoutingStore(None))

    models = {m["id"]: m for m in client.get("/v1/models", headers=AUTH).json()["data"]}

    routed = models["tenax/auto"]["capabilities"]
    assert routed["streaming"] is True  # b can stream
    assert routed["stream_usage"] is False  # only c does, and c has no price so is never routed
    assert models["c"]["capabilities"]["stream_usage"] is True  # but it can be named


# --- the policy's timeout budget caps the upstream call ---------------------------------------


def test_a_policys_deadline_caps_a_slower_deployment(gateway: GatewayFactory) -> None:
    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(1.5)
        return httpx2.Response(200, json=_completion())

    strict = policy_document(
        ["cheap", "fast"],
        routing=routing("lowest_estimated_cost", ["cheap", "fast"]),
        constraints={
            # `fast` is predicted to take 450 ms, so it is eligible; the deployments
            # themselves would allow 5 s, and this upstream takes 1.5 s.
            "deadline_ms": 600,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
        reliability={
            "max_total_attempts": 1,
            "retry_transient_statuses": [],
            "fallback_before_first_byte": False,
            "fallback_after_first_byte": False,
            "timeout_connect_ms": 100,
            "timeout_first_byte_ms": 500,
        },
    )
    client = gateway(slow, catalog=catalog(), routing=FakeRoutingStore(strict))

    started = time.monotonic()
    response = post(client)

    error_of(response, status=504, code="UPSTREAM_TIMEOUT")
    assert time.monotonic() - started < 1.2  # cut at the policy's 0.6 s, not the 5 s deployment


def test_a_policy_cannot_lengthen_a_deployments_own_timeouts() -> None:
    from app.routing.service import with_policy_timeouts

    deployment = make_deployment("d", connect_timeout_seconds=0.5)
    generous = policy_document(
        ["d"],
        constraints={
            "deadline_ms": 600_000,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
        reliability={
            "max_total_attempts": 1,
            "timeout_connect_ms": 60_000,
            "timeout_first_byte_ms": 90_000,
        },
    )

    capped = with_policy_timeouts(deployment, generous)

    assert capped.connect_timeout_seconds == 0.5
    assert capped.first_byte_timeout_seconds == deployment.first_byte_timeout_seconds
    assert capped.request_deadline_seconds == deployment.request_deadline_seconds
    assert capped.connect_timeout_seconds < capped.first_byte_timeout_seconds
    assert capped.first_byte_timeout_seconds <= capped.request_deadline_seconds


# --- canaries -------------------------------------------------------------------------

CANARY_ID = uuid.UUID(int=0xCA7A)


def cheapest_version_two() -> Any:
    """The same policy's next version, which prefers the fast deployment."""
    return policy_document(
        ["cheap", "fast"], routing=routing("lowest_predicted_latency", ["cheap", "fast"])
    )


def test_a_canary_splits_requests_by_hash_and_records_the_arm(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    upstream = UpstreamLog(upstream_ok)
    store = FakeRoutingStore(cheapest(), canary=(CANARY_ID, 50, cheapest_version_two()))
    client = gateway(upstream, catalog=catalog(), routing=store)

    responses = [post(client) for _ in range(40)]

    arms = {
        request.start.request_id: request.start.canary_arm for request in ledger.requests.values()
    }
    assert set(arms.values()) == {"baseline", "candidate"}
    for response, request in zip(responses, upstream.requests, strict=True):
        request_id = response.headers["x-tenax-request-id"]
        arm = assign_arm(str(CANARY_ID), request_id, percent=50)
        assert arms[request_id] == arm
        assert request.url.host == ("fast.test" if arm == "candidate" else "cheap.test")
        version = 2 if arm == "candidate" else 1
        assert response.headers["x-tenax-policy-version"].endswith(f"@{version}")
    assert {request.start.canary_id for request in ledger.requests.values()} == {CANARY_ID}


def test_a_named_deployment_is_in_neither_arm(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    store = FakeRoutingStore(cheapest(), canary=(CANARY_ID, 50, cheapest_version_two()))
    client = gateway(catalog=catalog(), routing=store)

    for _ in range(12):
        response = post(client, {**VALID_REQUEST, "model": "cheap"})
        assert response.headers["x-tenax-policy-version"].endswith("@1")

    assert {(r.start.canary_id, r.start.canary_arm) for r in ledger.requests.values()} == {
        (None, None)
    }


def test_without_a_canary_no_arm_is_recorded(
    gateway: GatewayFactory, ledger: RecordingLedger
) -> None:
    client = gateway(catalog=catalog(), routing=FakeRoutingStore(cheapest()))

    assert post(client).status_code == 200

    assert (ledger.only.start.canary_id, ledger.only.start.canary_arm) == (None, None)
