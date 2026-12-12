"""The Decision Explorer over HTTP: request history and per-request traces.

A trace is metadata: what was decided, which targets were tried in what order, what
each used and cost. No content is stored, so none can be returned.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.models import InferenceRequest, Organization, RateCard
from tests.conftest import (
    Actor,
    ActorFactory,
    FakeClock,
    add_member,
    create_org,
    create_project,
    error_of,
)
from tests.factories import add_deployment, add_provider
from tests.traffic import Call, Owner, add_policy_version, add_request, add_shadow, owner_of


@pytest.fixture
def owner(people: ActorFactory) -> Actor:
    return people("owner@acme.example")


@pytest.fixture
def org(owner: Actor) -> dict[str, Any]:
    return create_org(owner, "Acme")


@pytest.fixture
def project(owner: Actor, org: dict[str, Any]) -> dict[str, Any]:
    return create_project(owner, org["id"], "Support")


def member(people: ActorFactory, owner: Actor, org: dict[str, Any], role: str) -> Actor:
    if role == "owner":
        return owner
    email = f"{role}@acme.example"
    person = people(email)
    add_member(owner, org["id"], email, role)
    return person


def ids(org: dict[str, Any], project: dict[str, Any]) -> Owner:
    return owner_of(org, project)


def ok(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def requests_url(org: dict[str, Any]) -> str:
    return f"/api/v1/organizations/{org['id']}/requests"


def failover(
    db: Session, org: dict[str, Any], project: dict[str, Any], clock: FakeClock, **extra: Any
) -> InferenceRequest:
    """The demo's failover: a 503, a target skipped by its breaker, then a fallback."""
    return add_request(
        db,
        **ids(org, project),
        started_at=clock.current - timedelta(minutes=5),
        duration_ms=180,
        calls=[
            Call.failed("mock-503", response_status=503, duration_ms=20, reservation="0.01"),
            Call.skipped("mock-open", "CIRCUIT_OPEN", offset_ms=21),
            Call(
                alias="mock-claude",
                kind="fallback",
                provider="anthropic",
                offset_ms=25,
                first_byte_ms=60,
                duration_ms=150,
                tokens=(12, 30),
                cost="0.000123",
                reservation="0.01",
            ),
        ],
        **extra,
    )


# --- the list ---------------------------------------------------------------------------------


def test_requests_are_listed_newest_first_with_their_attempt_summary(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        older = add_request(db, **ids(org, project), started_at=clock.current - timedelta(hours=2))
        newer = failover(db, org, project, clock)

    body = ok(owner.get(requests_url(org)))

    assert body["total"] == 2
    assert [item["request_id"] for item in body["data"]] == [newer.request_id, older.request_id]
    item = body["data"][0]
    assert item["route_id"] == f"rt_{newer.id.hex}"
    assert item["project"] == {"id": project["id"], "name": "Support"}
    assert item["status"] == "succeeded"
    assert item["served_alias"] == "mock-claude"
    assert item["served_provider"] == "anthropic"
    assert (item["attempts_sent"], item["retries"], item["fallbacks"], item["skipped"]) == (
        2,
        0,
        1,
        1,
    )
    assert item["cost_usd"] == "0.000123"
    assert item["cost_uncertain"] is False
    assert item["decision_recorded"] is True
    assert body["keys_visible"] is True
    assert body["spend_visible"] is True


def test_requests_are_filtered_by_what_happened_to_them(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    hour_ago = clock.current - timedelta(hours=1)
    with Session(engine) as db:
        fell_back = failover(db, org, project, clock)
        plain = add_request(db, **ids(org, project), started_at=hour_ago, task_class="classify")
        failed = add_request(
            db,
            **ids(org, project),
            started_at=hour_ago,
            calls=[Call.failed("mock-fast", "timeout")],
            error_code="UPSTREAM_TIMEOUT",
        )
        version = add_policy_version(db, **ids(org, project), name="cheapest")
        routed = add_request(
            db, **ids(org, project), started_at=hour_ago, policy_version_id=version.id
        )
        lab = add_request(db, **ids(org, project), started_at=hour_ago, origin="lab")

    def matching(**params: Any) -> list[str]:
        body = ok(owner.get(requests_url(org), params=params))
        return sorted(item["request_id"] for item in body["data"])

    assert matching(has_fallback="true") == [fell_back.request_id]
    assert fell_back.request_id not in matching(has_fallback="false")
    assert matching(status="failed") == [failed.request_id]
    assert matching(error="UPSTREAM_TIMEOUT") == [failed.request_id]
    # An attempt's error type matches too.
    assert matching(error="CIRCUIT_OPEN") == [fell_back.request_id]
    assert matching(provider="anthropic") == [fell_back.request_id]
    assert matching(alias="mock-claude") == [fell_back.request_id]
    assert matching(task_class="classify") == [plain.request_id]
    assert matching(policy="cheapest") == [routed.request_id]
    assert matching(request_id=plain.request_id) == [plain.request_id]
    assert matching(origin="lab") == [lab.request_id]
    assert lab.request_id not in matching(origin="api")
    labelled = ok(owner.get(requests_url(org), params={"request_id": lab.request_id}))
    assert labelled["data"][0]["origin"] == "lab"


def test_requests_sort_with_missing_values_last_and_page(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    at = clock.current - timedelta(hours=1)
    with Session(engine) as db:
        rows = [
            add_request(db, **ids(org, project), started_at=at, duration_ms=duration)
            for duration in (300, None, 100, 200)
        ]

    body = ok(
        owner.get(requests_url(org), params={"sort": "duration_ms", "order": "asc", "limit": 3})
    )
    assert [item["duration_ms"] for item in body["data"]] == [100, 200, 300]
    assert body["total"] == 4
    rest = ok(
        owner.get(
            requests_url(org),
            params={"sort": "duration_ms", "order": "asc", "limit": 3, "offset": 3},
        )
    )
    assert [item["request_id"] for item in rest["data"]] == [rows[1].request_id]


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"request_id": "req_not-a-gateway-id"}, "request_id"),
        ({"status": "lost"}, "status"),
        ({"sort": "prompt"}, "sort"),
        ({"error": "x" * 41}, "error"),
        ({"provider": "'; drop table"}, "provider"),
        ({"limit": "101"}, "limit"),
    ],
)
def test_list_parameters_are_validated(
    owner: Actor, org: dict[str, Any], params: dict[str, str], field: str
) -> None:
    error = error_of(owner.get(requests_url(org), params=params), 400, "INVALID_REQUEST")
    assert field in error["message"]


# --- roles ------------------------------------------------------------------------------------


def test_keys_are_named_only_for_those_who_may_read_keys(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
) -> None:
    created = owner.post(f"/api/v1/projects/{project['id']}/keys", {"name": "web app"})
    assert created.status_code == 201, created.text
    key = created.json()
    with Session(engine) as db:
        row = add_request(
            db,
            **ids(org, project),
            started_at=clock.current - timedelta(minutes=1),
            key_id=uuid.UUID(key["id"]),
        )

    engineer = member(people, owner, org, "engineer")
    seen = ok(engineer.get(requests_url(org)))["data"][0]["key"]
    assert seen == {"id": key["id"], "name": "web app", "prefix": key["key_prefix"]}

    analyst = member(people, owner, org, "analyst")
    listed = ok(analyst.get(requests_url(org)))
    assert listed["keys_visible"] is False
    assert listed["data"][0]["key"] is None
    trace = ok(analyst.get(f"/api/v1/requests/{row.request_id}"))
    assert trace["request"]["key"] is None
    assert trace["keys_visible"] is False
    error_of(analyst.get(requests_url(org), params={"key_id": key["id"]}), 403, "FORBIDDEN")


@pytest.mark.parametrize(
    ("role", "status"),
    [("owner", 200), ("admin", 200), ("engineer", 200), ("analyst", 200), ("viewer", 403)],
)
def test_who_may_read_traces(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
    role: str,
    status: int,
) -> None:
    with Session(engine) as db:
        row = failover(db, org, project, clock)
    actor = member(people, owner, org, role)

    for path in (
        requests_url(org),
        f"/api/v1/requests/{row.request_id}",
        f"/api/v1/requests/{row.request_id}/attempts",
        f"/api/v1/requests/{row.request_id}/decision",
    ):
        response = actor.get(path)
        assert response.status_code == status, (path, response.text)
        if status == 403:
            error_of(response, 403, "FORBIDDEN")


def test_another_organizations_request_is_answered_as_missing(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
) -> None:
    with Session(engine) as db:
        row = failover(db, org, project, clock)
    bob = people("bob@else.example")
    bob_org = create_org(bob, "Else")
    unknown = f"req_{uuid.uuid4().hex}"

    for suffix in ("", "/attempts", "/decision"):
        theirs = error_of(bob.get(f"/api/v1/requests/{row.request_id}{suffix}"), 404, "NOT_FOUND")
        missing = error_of(bob.get(f"/api/v1/requests/{unknown}{suffix}"), 404, "NOT_FOUND")
        assert theirs["message"] == missing["message"] == "No such request."
    error_of(bob.get(requests_url(org)), 404, "NOT_FOUND")
    assert ok(bob.get(requests_url(bob_org)))["total"] == 0
    # Nor does a filter on another organization's request id reveal it.
    found = ok(bob.get(requests_url(bob_org), params={"request_id": row.request_id}))
    assert found["data"] == []


def test_signed_out_callers_get_401(people: ActorFactory) -> None:
    anonymous = people.anonymous()
    error_of(anonymous.get(f"/api/v1/requests/req_{uuid.uuid4().hex}"), 401, "UNAUTHORIZED")


# --- one request ------------------------------------------------------------------------------


def test_a_trace_shows_the_attempt_waterfall_cost_and_reservations(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        organization = db.get(Organization, uuid.UUID(org["id"]))
        assert organization is not None
        claude = add_deployment(
            db, organization, add_provider(db, organization), "mock-claude", model_id="claude-x"
        )
        card = db.query(RateCard).filter_by(deployment_id=claude.id).one()
        db.commit()
        claude_id, card_id = claude.id, card.id
        row = add_request(
            db,
            **ids(org, project),
            started_at=clock.current - timedelta(minutes=5),
            duration_ms=180,
            calls=[
                Call.failed("mock-503", duration_ms=20, reservation="0.01"),
                Call.skipped("mock-open", "CIRCUIT_OPEN", offset_ms=21),
                Call(
                    alias="mock-claude",
                    kind="fallback",
                    provider="anthropic",
                    deployment_id=claude_id,
                    offset_ms=25,
                    first_byte_ms=60,
                    duration_ms=150,
                    tokens=(12, 30),
                    cost="0.000123",
                    rate_card_id=card_id,
                    reservation="0.01",
                ),
            ],
        )

    body = ok(owner.get(f"/api/v1/requests/{row.request_id}"))

    waterfall = [
        (a["ordinal"], a["kind"], a["outcome"], a["alias"], a["usage_status"], a["offset_ms"])
        for a in body["attempts"]
    ]
    assert waterfall == [
        (1, "initial", "failed", "mock-503", "none", 0),
        (2, "fallback", "skipped", "mock-open", "none", 21),
        (3, "fallback", "succeeded", "mock-claude", "reported", 25),
    ]
    assert body["attempts"][0]["error_type"] == "unavailable"
    assert body["attempts"][1]["error_type"] == "CIRCUIT_OPEN"
    served = body["attempts"][2]
    assert served["deployment"] == {
        "id": str(claude_id),
        "name": "mock-claude",
        "model_id": "claude-x",
    }
    assert served["usage"] == {
        "input_tokens": 12,
        "output_tokens": 30,
        "total_tokens": 42,
        "source": "provider_reported",
        "confidence": "reported",
    }
    assert served["cost"]["amount_usd"] == "0.000123"
    assert served["cost"]["source"] == "calculated_from_reported_usage"
    assert served["cost"]["uncertain"] is False
    assert served["cost"]["rate_card"]["input_per_million"] == "0.1"
    assert served["cost"]["rate_card"]["output_per_million"] == "0.4"
    assert served["cost"]["rate_card"]["valid_from"] == date(2026, 1, 1).isoformat()
    assert [(r["attempt_ordinal"], r["state"]) for r in body["reservations"]] == [
        (1, "settled"),
        (3, "settled"),
    ]
    assert body["request"]["served_deployment"]["name"] == "mock-claude"
    assert body["request"]["cost_usd"] == "0.000123"
    attempts = ok(owner.get(f"/api/v1/requests/{row.request_id}/attempts"))
    assert attempts["data"] == body["attempts"]
    assert "content" not in str(body).lower()


def test_a_trace_carries_the_decision_explanation_and_margin(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        version = add_policy_version(db, **ids(org, project), name="balanced", version=3)
        row = failover(db, org, project, clock, policy_version_id=version.id)
        version_id = version.id

    decision = ok(owner.get(f"/api/v1/requests/{row.request_id}/decision"))

    assert decision["recorded"] is True
    explained = decision["decision"]
    assert explained["route_id"] == f"rt_{row.id.hex}"
    assert explained["policy"] == {"id": str(version_id), "name": "balanced", "version": 3}
    assert explained["selected_alias"] == "mock-503"
    assert explained["ranking"] == ["mock-503", "mock-fast", "mock-premium"]
    assert explained["input_tokens"] == {"tokens": 12, "source": "gateway_estimate"}
    assert explained["candidates"][0]["deployment"] == "mock-fast"
    assert explained["candidates"][0]["estimated_cost_usd"] == "0.00002"
    assert explained["margin"]["runner_up_deployment"] == "mock-fast"
    assert explained["margin"]["score_margin"] == 0.1
    assert explained["margin"]["flip_conditions"][0]["objective"] == "cost"
    assert explained["evaluation_ms"] == "0.25"
    assert decision["shadow"] is None
    trace = ok(owner.get(f"/api/v1/requests/{row.request_id}"))
    assert trace["decision"] == explained
    assert trace["request"]["policy"]["name"] == "balanced"


def test_a_trace_without_a_recorded_decision_says_so(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        row = failover(db, org, project, clock, record_decision=False)

    trace = ok(owner.get(f"/api/v1/requests/{row.request_id}"))
    assert trace["decision"] is None
    assert trace["request"]["decision_recorded"] is False
    # The attempts are on the request path and are always there.
    assert len(trace["attempts"]) == 3
    view = ok(owner.get(f"/api/v1/requests/{row.request_id}/decision"))
    assert view == {
        "request_id": row.request_id,
        "recorded": False,
        "decision": None,
        "shadow": None,
    }


def test_a_trace_shows_the_shadow_decision_as_an_estimate(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        version = add_policy_version(db, **ids(org, project), name="cheapest")
        row = failover(db, org, project, clock)
        add_shadow(
            db,
            row,
            version_id=version.id,
            would_select="mock-fast",
            served="mock-503",
            cost="0.00001",
        )

    shadow = ok(owner.get(f"/api/v1/requests/{row.request_id}"))["shadow"]
    assert shadow["would_select_alias"] == "mock-fast"
    assert shadow["served_alias"] == "mock-503"
    assert shadow["agrees"] is False
    assert shadow["estimated_cost_usd"] == "0.00001"
    assert shadow["provenance"] == "estimated"
    assert shadow["policy"]["name"] == "cheapest"


def test_uncertain_cost_is_labelled_uncertain(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        row = add_request(
            db,
            **ids(org, project),
            started_at=clock.current - timedelta(minutes=2),
            status="interrupted",
            calls=[
                Call(
                    outcome="interrupted",
                    error_type="stream_interrupted",
                    tokens=(50, 512),
                    tokens_reported=False,
                    cost="0.0003",
                    cost_uncertain=True,
                )
            ],
        )

    trace = ok(owner.get(f"/api/v1/requests/{row.request_id}"))
    assert trace["request"]["cost_usd"] == "0.0003"
    assert trace["request"]["cost_uncertain"] is True
    cost = trace["attempts"][0]["cost"]
    assert cost == {
        "amount_usd": "0.0003",
        "currency": "USD",
        "source": "reservation_upper_bound",
        "uncertain": True,
        "rate_card": None,
    }
    assert trace["attempts"][0]["usage"]["confidence"] == "upper_bound"
    assert Decimal(cost["amount_usd"]) > 0
