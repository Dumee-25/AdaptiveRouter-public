"""Insights over HTTP: overview, usage and cost, latency, observe mode (SPEC.md section 19).

Every number asserted here is derived by hand from the rows the test wrote, which
is the point: what Insights shows must trace back to persisted records.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.models import Organization, Project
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
from tests.traffic import (
    Call,
    Decided,
    Owner,
    add_policy_version,
    add_request,
    add_shadow,
    owner_of,
)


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


def url(org: dict[str, Any], view: str) -> str:
    return f"/api/v1/organizations/{org['id']}/insights/{view}"


def ok(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def ago(clock: FakeClock, **delta: float) -> datetime:
    return clock.current - timedelta(**delta)


# --- overview ---------------------------------------------------------------------------------


def test_an_empty_window_shows_zeros_and_nothing_invented(
    owner: Actor, org: dict[str, Any], clock: FakeClock
) -> None:
    body = ok(owner.get(url(org, "overview")))

    assert body["window"] == {
        "since": "2026-10-12T09:00:00Z",
        "until": "2026-10-13T09:00:00Z",
        "basis": "request_started_at",
    }
    assert body["requests"]["total"] == 0
    assert set(body["requests"]["by_status"].values()) == {0}
    assert body["requests"]["success_rate_percent"] is None
    assert body["attempts"]["sent"] == 0
    assert body["latency"]["request_duration"] == {
        "samples": 0,
        "p50_ms": None,
        "p95_ms": None,
        "provenance": "measured",
    }
    assert body["spend"]["total_usd"] == "0"
    assert body["served_by"] == []
    assert body["decisions"] == {"requests": 0, "recorded": 0, "missing": 0, "settle_seconds": 60}
    assert body["alerts"] == []


def test_the_overview_counts_requests_attempts_retries_and_fallbacks(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    at = ago(clock, hours=2)
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=at)
        # Failover: the initial target fails, the next is skipped by its breaker, a third serves.
        add_request(
            db,
            **ids(org, project),
            started_at=at,
            calls=[
                Call.failed("mock-503"),
                Call.skipped("mock-open", "CIRCUIT_OPEN"),
                Call(alias="mock-claude", kind="fallback", provider="anthropic", offset_ms=40),
            ],
        )
        add_request(
            db,
            **ids(org, project),
            started_at=at,
            calls=[Call.failed("mock-fast", "timeout"), Call(kind="retry", offset_ms=35)],
            streamed=True,
        )
        add_request(
            db,
            **ids(org, project),
            started_at=at,
            calls=[Call.failed("mock-fast")],
            error_code="UPSTREAM_UNAVAILABLE",
        )
        add_request(
            db, **ids(org, project), started_at=at, calls=[], status="in_progress", duration_ms=None
        )
        # Outside the window: not counted.
        add_request(db, **ids(org, project), started_at=ago(clock, hours=30))

    body = ok(owner.get(url(org, "overview")))

    requests = body["requests"]
    assert requests["total"] == 5
    assert requests["by_status"]["succeeded"] == 3
    assert requests["by_status"]["failed"] == 1
    assert requests["by_status"]["in_progress"] == 1
    assert requests["streamed"] == 1
    assert requests["success_rate_percent"] == "75.0"  # 3 of the 4 that finished
    attempts = body["attempts"]
    assert attempts["sent"] == 6
    assert (attempts["initial"], attempts["retries"], attempts["fallbacks"]) == (4, 1, 1)
    assert attempts["skipped"] == 1
    assert attempts["requests_with_retry"] == 1
    assert attempts["requests_with_fallback"] == 1
    assert attempts["skipped_by_reason"] == [{"code": "CIRCUIT_OPEN", "count": 1}]
    assert attempts["failed_by_error"] == [
        {"code": "unavailable", "count": 2},
        {"code": "timeout", "count": 1},
    ]
    served = {(item["alias"], item["provider"]): item["requests"] for item in body["served_by"]}
    assert served == {("mock-fast", "mock"): 2, ("mock-claude", "anthropic"): 1}
    codes = {alert["code"]: alert for alert in body["alerts"]}
    assert codes["CIRCUIT_OPEN_SKIPS"]["count"] == 1


def test_percentiles_are_exact_nearest_rank_over_every_sample(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        for duration in range(10, 101, 10):
            add_request(
                db,
                **ids(org, project),
                started_at=ago(clock, hours=1),
                duration_ms=duration,
                calls=[Call(first_byte_ms=duration // 10)],
            )
        # A failed request's duration is not a latency of success.
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, hours=1),
            duration_ms=99_999,
            calls=[Call.failed("mock-fast")],
        )

    latency = ok(owner.get(url(org, "overview")))["latency"]

    # Ten values: p50 is the 5th (ceil(0.5 * 10)), p95 the 10th (ceil(0.95 * 10)).
    assert latency["request_duration"] == {
        "samples": 10,
        "p50_ms": 50,
        "p95_ms": 100,
        "provenance": "measured",
    }
    assert latency["upstream_first_byte"]["samples"] == 10
    assert latency["upstream_first_byte"]["p95_ms"] == 10


def test_spend_separates_calculated_cost_from_upper_bounds(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        add_request(
            db, **ids(org, project), started_at=ago(clock, hours=1), calls=[Call(cost="0.5")]
        )
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, hours=1),
            calls=[
                Call(
                    cost="0.25",
                    cost_uncertain=True,
                    tokens=(100, 400),
                    tokens_reported=False,
                    outcome="interrupted",
                )
            ],
            status="interrupted",
        )
        # Usage but no rate card: tokens are counted, the call is unpriced.
        add_request(
            db, **ids(org, project), started_at=ago(clock, hours=1), calls=[Call(cost=None)]
        )

    body = ok(owner.get(url(org, "overview")))

    assert body["spend"] == {
        "currency": "USD",
        "total_usd": "0.75",
        "calculated_usd": "0.5",
        "upper_bound_usd": "0.25",
        "attempts_costed": 2,
        "attempts_uncertain": 1,
    }
    assert body["tokens"] == {
        "input_reported": 20,
        "output_reported": 40,
        "attempts_reported": 2,
        "input_upper_bound": 100,
        "output_upper_bound": 400,
        "attempts_upper_bound": 1,
    }
    uncertain = next(alert for alert in body["alerts"] if alert["code"] == "UNCERTAIN_SPEND")
    assert uncertain["count"] == 1

    usage = ok(owner.get(url(org, "usage")))
    assert usage["totals"]["unpriced_attempts"] == 1
    assert usage["totals"]["spend"]["total_usd"] == "0.75"
    assert usage["data"][0]["label"] == "Support"
    assert usage["data"][0]["spend"]["upper_bound_usd"] == "0.25"


# --- usage ------------------------------------------------------------------------------------


def test_usage_by_model_counts_each_attempt_where_it_was_sent(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        organization = db.get(Organization, uuid.UUID(org["id"]))
        assert organization is not None
        provider = add_provider(db, organization)
        fast = add_deployment(db, organization, provider, "mock-fast", model_id="fast-1")
        premium = add_deployment(db, organization, provider, "mock-premium", model_id="prem-1")
        db.commit()
        fast_id, premium_id = fast.id, premium.id
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, hours=3),
            calls=[
                Call(
                    alias="mock-fast",
                    deployment_id=fast_id,
                    outcome="interrupted",
                    cost="0.1",
                    cost_uncertain=True,
                ),
                Call(alias="mock-premium", deployment_id=premium_id, kind="fallback", cost="0.2"),
            ],
        )
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, hours=2),
            calls=[Call(alias="mock-fast", deployment_id=fast_id, cost="0.05")],
        )

    body = ok(owner.get(url(org, "usage"), params={"group_by": "model"}))

    groups = {group["label"]: group for group in body["data"]}
    assert set(groups) == {"mock-fast", "mock-premium"}
    assert groups["mock-fast"]["detail"] == "fast-1"
    assert groups["mock-fast"]["key"] == str(fast_id)
    assert groups["mock-fast"]["requests"] == 2
    assert groups["mock-fast"]["attempts"] == 2
    assert groups["mock-fast"]["spend"]["total_usd"] == "0.15"
    assert groups["mock-fast"]["spend"]["upper_bound_usd"] == "0.1"
    assert groups["mock-premium"]["requests"] == 1
    assert groups["mock-premium"]["spend"]["total_usd"] == "0.2"
    # The breakdown adds up to the total; requests are counted once in the total.
    assert body["totals"]["spend"]["total_usd"] == "0.35"
    assert body["totals"]["requests"] == 2
    assert body["total"] == 2
    # Biggest spend first.
    assert [group["label"] for group in body["data"]] == ["mock-premium", "mock-fast"]


def test_usage_by_day_lists_every_day_of_the_window(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=datetime(2026, 10, 11, 12, tzinfo=UTC))

    body = ok(
        owner.get(
            url(org, "usage"),
            params={
                "group_by": "day",
                "since": "2026-10-10T00:00:00Z",
                "until": "2026-10-13T00:00:00Z",
            },
        )
    )

    assert [(group["key"], group["requests"]) for group in body["data"]] == [
        ("2026-10-10", 0),
        ("2026-10-11", 1),
        ("2026-10-12", 0),
    ]


def test_usage_by_key_names_keys_only_for_those_who_may_read_them(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
) -> None:
    key = ok_created(owner.post(f"/api/v1/projects/{project['id']}/keys", {"name": "web app"}))
    with Session(engine) as db:
        add_request(
            db, **ids(org, project), started_at=ago(clock, hours=1), key_id=uuid.UUID(key["id"])
        )
        add_request(db, **ids(org, project), started_at=ago(clock, hours=1))

    body = ok(owner.get(url(org, "usage"), params={"group_by": "key"}))
    labels = {group["label"]: group for group in body["data"]}
    assert labels["web app"]["detail"] == key["key_prefix"]
    assert labels["No key recorded"]["requests"] == 1

    analyst = member(people, owner, org, "analyst")
    error_of(analyst.get(url(org, "usage"), params={"group_by": "key"}), 403, "FORBIDDEN")
    assert ok(analyst.get(url(org, "usage")))["totals"]["requests"] == 2


def ok_created(response: Any) -> dict[str, Any]:
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# --- windows and scope ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("view", "params", "field"),
    [
        ("overview", {"since": "2026-10-13T09:00:00Z", "until": "2026-10-13T08:00:00Z"}, "since"),
        ("usage", {"since": "2026-08-01T00:00:00Z", "until": "2026-10-01T00:00:00Z"}, "since"),
        ("latency", {"since": "2026-10-01T00:00:00Z", "bucket": "hour"}, "bucket"),
        ("usage", {"group_by": "tenant"}, "group_by"),
    ],
)
def test_windows_and_options_are_validated(
    owner: Actor, org: dict[str, Any], view: str, params: dict[str, str], field: str
) -> None:
    error = error_of(owner.get(url(org, view), params=params), 400, "INVALID_REQUEST")
    assert field in error["message"]


def test_a_project_filter_must_be_one_of_the_organizations_projects(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    other = people("other@else.example")
    elsewhere = create_project(other, create_org(other, "Else")["id"], "Theirs")

    for view in ("overview", "usage", "latency"):
        response = owner.get(url(org, view), params={"project_id": elsewhere["id"]})
        assert error_of(response, 404, "NOT_FOUND")["message"] == "No such project."


def test_a_project_filter_narrows_every_view(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    second = create_project(owner, org["id"], "Search")
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=ago(clock, hours=1), calls=[Call(cost="1")])
        add_request(db, **ids(org, second), started_at=ago(clock, hours=1), calls=[Call(cost="2")])

    whole = ok(owner.get(url(org, "overview")))
    narrowed = ok(owner.get(url(org, "overview"), params={"project_id": second["id"]}))

    assert whole["requests"]["total"] == 2
    assert whole["spend"]["total_usd"] == "3"
    assert narrowed["requests"]["total"] == 1
    assert narrowed["spend"]["total_usd"] == "2"
    assert narrowed["project_id"] == second["id"]
    by_project = ok(owner.get(url(org, "usage"), params={"group_by": "project"}))
    assert [(g["label"], g["spend"]["total_usd"]) for g in by_project["data"]] == [
        ("Search", "2"),
        ("Support", "1"),
    ]


# --- roles ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "overview", "spend", "usage", "latency"),
    [
        ("owner", 200, True, 200, 200),
        ("admin", 200, True, 200, 200),
        ("engineer", 200, True, 200, 200),
        ("analyst", 200, True, 200, 200),
        ("viewer", 200, False, 403, 200),
    ],
)
def test_who_may_read_which_view(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
    role: str,
    overview: int,
    spend: bool,
    usage: int,
    latency: int,
) -> None:
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=ago(clock, hours=1))
    actor = member(people, owner, org, role)

    response = actor.get(url(org, "overview"))
    assert response.status_code == overview
    body = response.json()
    assert body["requests"]["total"] == 1
    assert (body["spend"] is not None) is spend
    assert (body["tokens"] is not None) is spend
    assert actor.get(url(org, "usage")).status_code == usage
    assert actor.get(url(org, "latency")).status_code == latency


def test_signed_out_callers_get_401(people: ActorFactory, org: dict[str, Any]) -> None:
    anonymous = people.anonymous()
    for view in ("overview", "usage", "latency"):
        error_of(anonymous.get(url(org, view)), 401, "UNAUTHORIZED")


def test_another_organization_sees_neither_the_views_nor_the_numbers(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
) -> None:
    bob = people("bob@else.example")
    bob_org = create_org(bob, "Else")
    bob_project = create_project(bob, bob_org["id"], "Theirs")
    with Session(engine) as db:
        for _ in range(3):
            add_request(
                db, **ids(org, project), started_at=ago(clock, hours=1), calls=[Call(cost="1")]
            )
        add_request(
            db, **ids(bob_org, bob_project), started_at=ago(clock, hours=1), calls=[Call(cost="7")]
        )

    for view in ("overview", "usage", "latency"):
        error = error_of(bob.get(url(org, view)), 404, "NOT_FOUND")
        assert error["message"] == "No such organization."
    error_of(bob.get(f"/api/v1/projects/{project['id']}/insights/observe-mode"), 404, "NOT_FOUND")

    mine = ok(bob.get(url(bob_org, "overview")))
    assert mine["requests"]["total"] == 1
    assert mine["spend"]["total_usd"] == "7"
    theirs = ok(owner.get(url(org, "overview")))
    assert theirs["requests"]["total"] == 3
    assert theirs["spend"]["total_usd"] == "3"


# --- latency and reliability ------------------------------------------------------------------


def test_latency_has_a_point_for_every_bucket_and_a_row_per_deployment(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    hour = datetime(2026, 10, 13, 6, 15, tzinfo=UTC)
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=hour, duration_ms=200)
        add_request(
            db,
            **ids(org, project),
            started_at=hour,
            duration_ms=400,
            calls=[
                Call.failed("mock-503"),
                Call.skipped("mock-open", "CONCURRENCY_FULL"),
                Call(alias="mock-claude", kind="fallback", provider="anthropic", first_byte_ms=80),
            ],
        )
        add_request(
            db,
            **ids(org, project),
            started_at=hour,
            calls=[Call.failed("mock-503")],
            error_code="UPSTREAM_UNAVAILABLE",
        )

    body = ok(owner.get(url(org, "latency")))

    assert body["bucket"] == "hour"
    assert len(body["series"]) == 24
    point = next(p for p in body["series"] if p["bucket_start"] == "2026-10-13T06:00:00Z")
    assert point["requests"] == 3
    assert point["by_status"]["succeeded"] == 2
    assert point["by_status"]["failed"] == 1
    assert point["with_fallback"] == 1
    assert point["request_duration"]["samples"] == 2
    assert point["request_duration"]["p50_ms"] == 200
    assert point["request_duration"]["p95_ms"] == 400
    empty = next(p for p in body["series"] if p["bucket_start"] == "2026-10-13T05:00:00Z")
    assert empty["requests"] == 0
    assert empty["request_duration"]["p50_ms"] is None

    rows = {row["alias"]: row for row in body["deployments"]}
    assert rows["mock-503"]["sent"] == 2
    assert rows["mock-503"]["failed"] == 2
    assert rows["mock-503"]["success_rate_percent"] == "0.0"
    assert rows["mock-503"]["errors"] == [{"code": "unavailable", "count": 2}]
    assert rows["mock-open"]["sent"] == 0
    assert rows["mock-open"]["skips"] == [{"code": "CONCURRENCY_FULL", "count": 1}]
    assert rows["mock-open"]["success_rate_percent"] is None
    assert rows["mock-claude"]["first_byte"]["p50_ms"] == 80
    assert body["request_outcomes"] == [
        {"status": "failed", "error_code": "UPSTREAM_UNAVAILABLE", "count": 1}
    ]


def test_long_windows_default_to_daily_points(
    owner: Actor, org: dict[str, Any], clock: FakeClock
) -> None:
    body = ok(owner.get(url(org, "latency"), params={"since": "2026-10-06T09:00:00Z"}))
    assert body["bucket"] == "day"
    assert body["series"][0]["bucket_start"] == "2026-10-06T00:00:00Z"
    assert len(body["series"]) == 8


# --- alerts -----------------------------------------------------------------------------------


def test_alerts_report_budgets_expired_reservations_and_stuck_requests(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
) -> None:
    created = owner.post(
        f"/api/v1/projects/{project['id']}/budgets", {"period": "daily", "limit_usd": "1"}
    )
    assert created.status_code == 201, created.text
    with Session(engine) as db:
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, minutes=30),
            calls=[Call(cost="2", reservation="3", reservation_state="expired")],
        )
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, hours=3),
            calls=[],
            status="in_progress",
            duration_ms=None,
        )

    alerts = {alert["code"]: alert for alert in ok(owner.get(url(org, "overview")))["alerts"]}

    assert alerts["BUDGET_EXHAUSTED"]["severity"] == "critical"
    assert alerts["BUDGET_EXHAUSTED"]["project"] == {"id": project["id"], "name": "Support"}
    assert alerts["RESERVATIONS_EXPIRED"]["count"] == 1
    assert alerts["REQUESTS_STUCK"]["count"] == 1

    viewer = member(people, owner, org, "viewer")
    seen = {alert["code"] for alert in ok(viewer.get(url(org, "overview")))["alerts"]}
    assert "BUDGET_EXHAUSTED" not in seen  # budgets.read
    assert "RESERVATIONS_EXPIRED" not in seen  # spend.read
    assert "REQUESTS_STUCK" in seen


def test_a_dropped_decision_is_shown_as_missing_not_hidden(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=ago(clock, minutes=10))
        add_request(
            db, **ids(org, project), started_at=ago(clock, minutes=10), record_decision=False
        )
        # Too recent to call missing: its decision may still be on its way.
        add_request(
            db, **ids(org, project), started_at=ago(clock, seconds=5), record_decision=False
        )

    body = ok(owner.get(url(org, "overview")))

    assert body["decisions"] == {"requests": 2, "recorded": 1, "missing": 1, "settle_seconds": 60}
    missing = next(a for a in body["alerts"] if a["code"] == "DECISIONS_NOT_RECORDED")
    assert missing["count"] == 1
    assert "application requests" in missing["message"]


def test_lab_calls_are_not_counted_as_missing_a_decision(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    """A Lab call keeps its decision with its run (ADR 0034), so it has none here."""
    with Session(engine) as db:
        add_request(db, **ids(org, project), started_at=ago(clock, minutes=10))
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, minutes=10),
            record_decision=False,
            origin="lab",
        )

    body = ok(owner.get(url(org, "overview")))

    assert body["decisions"] == {"requests": 1, "recorded": 1, "missing": 0, "settle_seconds": 60}
    assert "DECISIONS_NOT_RECORDED" not in {a["code"] for a in body["alerts"]}


# --- observe mode -----------------------------------------------------------------------------


def test_observe_mode_compares_served_and_shadow_choices_as_estimates(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
) -> None:
    with Session(engine) as db:
        shadow_version = add_policy_version(db, **ids(org, project), name="cheapest")
        version_id = shadow_version.id
        row = db.get(Project, uuid.UUID(project["id"]))
        assert row is not None
        row.shadow_policy_version_id = version_id
        db.commit()
        decided = Decided(
            selected="mock-premium",
            candidates={"mock-premium": ("0.0004", 200), "mock-fast": ("0.0001", 300)},
        )
        for agree in (True, True, False, False, False):
            request = add_request(
                db,
                **ids(org, project),
                started_at=ago(clock, hours=1),
                calls=[Call(alias="mock-premium")],
                decided=decided,
            )
            add_shadow(
                db,
                request,
                version_id=version_id,
                would_select="mock-premium" if agree else "mock-fast",
                served="mock-premium",
                cost="0.0004" if agree else "0.0001",
                latency_ms=200 if agree else 300,
            )

    response = owner.get(f"/api/v1/projects/{project['id']}/insights/observe-mode")
    body = ok(response)

    assert body["window"]["basis"] == "shadow_decision_created_at"
    assert body["shadow_policy"] == {"id": str(version_id), "name": "cheapest", "version": 1}
    assert body["shadow_decisions"] == 5
    assert body["compared"] == 5
    assert body["agreed"] == 2
    assert body["agreement_percent"] == "40.0"
    assert body["pairs"] == [
        {"served_alias": "mock-premium", "shadow_alias": "mock-fast", "agrees": False, "count": 3},
        {
            "served_alias": "mock-premium",
            "shadow_alias": "mock-premium",
            "agrees": True,
            "count": 2,
        },
    ]
    estimates = body["estimates"]
    assert estimates["provenance"] == "estimated"
    assert estimates["cost_pairs"] == 5
    assert estimates["served"]["estimated_cost_usd"] == "0.002"
    assert estimates["shadow"]["estimated_cost_usd"] == "0.0011"
    assert estimates["cost_difference_usd"] == "-0.0009"
    assert estimates["cost_difference_percent"] == "-45.0"
    assert estimates["served"]["predicted_latency_p50_ms"] == 200
    assert estimates["shadow"]["predicted_latency_p95_ms"] == 300
    assert "not measured savings" in estimates["methodology"]

    viewer = member(people, owner, org, "viewer")
    seen = ok(viewer.get(f"/api/v1/projects/{project['id']}/insights/observe-mode"))
    assert seen["agreed"] == 2
    assert seen["estimates"] is None


def test_observe_mode_without_shadow_decisions_is_empty(
    owner: Actor, project: dict[str, Any]
) -> None:
    body = ok(owner.get(f"/api/v1/projects/{project['id']}/insights/observe-mode"))
    assert body["shadow_decisions"] == 0
    assert body["agreement_percent"] is None
    assert body["pairs"] == []
    assert body["estimates"] is None
    assert body["shadow_policy"] is None


# --- calibration ------------------------------------------------------------------------------


def test_calibration_holds_predictions_against_the_first_attempt(
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    engine: Engine,
    clock: FakeClock,
    people: ActorFactory,
) -> None:
    who = ids(org, project)
    at = ago(clock, minutes=5)

    def decided(**values: Any) -> Decided:
        return Decided(candidates={"mock-fast": ("0.00002", 80)}, reliability=0.99, **values)

    with Session(engine) as db:
        for n in range(8):  # as predicted, but slower: 100 to 107 ms against 80
            add_request(
                db,
                **who,
                started_at=at,
                calls=[Call(duration_ms=100 + n, cost="0.00003")],
                decided=decided(),
            )
        fallback = [Call.failed("mock-fast"), Call(alias="mock-premium", kind="fallback")]
        for _ in range(4):
            add_request(db, **who, started_at=at, calls=fallback, decided=decided())
        # A stream has a reliability and a cost, but no comparable duration.
        add_request(
            db, **who, started_at=at, calls=[Call(cost="0.00003")], streamed=True, decided=decided()
        )
        # None of these says anything about the numbers routing used:
        add_request(db, **who, started_at=at, decided=decided(), origin="lab")
        add_request(db, **who, started_at=at, decided=decided(reason="EXPLICIT_ALIAS"))
        add_request(db, **who, started_at=at, calls=[Call(outcome="cancelled")], decided=decided())
        add_request(db, **who, started_at=at, record_decision=False)

    path = f"/api/v1/projects/{project['id']}/insights/calibration"
    body = ok(owner.get(path))

    assert (body["requests"], body["truncated"]) == (13, False)
    (entry,) = body["deployments"]
    assert (entry["alias"], entry["requests"]) == ("mock-fast", 13)
    reliability = entry["reliability"]
    assert (reliability["succeeded"], reliability["samples"]) == (9, 13)
    assert reliability["predicted"] == 0.99
    assert reliability["interval"]["upper"] < 0.99
    assert reliability["consistent"] is False
    latency = entry["latency"]
    assert (latency["pairs"], latency["predicted_median_ms"]) == (8, 80)
    assert (latency["observed_median_ms"], latency["median_difference_ms"]) == (103.5, 23.5)
    assert latency["consistent"] is False
    cost = entry["cost"]
    assert (cost["pairs"], cost["estimated_usd"], cost["calculated_usd"], cost["ratio"]) == (
        9,
        "0.00018",
        "0.00027",
        "1.50",
    )

    viewer = member(people, owner, org, "viewer")
    assert ok(viewer.get(path))["deployments"][0]["cost"] is None
    stranger = people("stranger@globex.example")
    create_org(stranger, "Globex")
    error_of(stranger.get(path), 404, "NOT_FOUND")


def test_calibration_says_nothing_without_a_prediction(
    owner: Actor, org: dict[str, Any], project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        add_request(
            db,
            **ids(org, project),
            started_at=ago(clock, minutes=1),
            decided=Decided(candidates={"mock-fast": (None, None)}),
        )

    body = ok(owner.get(f"/api/v1/projects/{project['id']}/insights/calibration"))

    (entry,) = body["deployments"]
    assert entry["reliability"]["predicted"] is None
    assert entry["reliability"]["consistent"] is None
    assert (entry["latency"]["pairs"], entry["latency"]["median_difference_ms"]) == (0, None)
    assert (entry["cost"]["pairs"], entry["cost"]["ratio"]) == (0, None)
