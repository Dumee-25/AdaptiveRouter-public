"""Budgets, key limits and deployment capacity over HTTP (SPEC.md sections 8.3, 14.2).

The gateway enforces them (tested there); here the contract is what this API
stores, shows, audits, and who may change it.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.models import (
    AuditEvent,
    BudgetPeriod,
    CostObservation,
    InferenceRequest,
    UpstreamAttempt,
)
from tests.conftest import (
    Actor,
    ActorFactory,
    FakeClock,
    add_member,
    create_org,
    create_project,
    error_of,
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


def budgets_url(project: dict[str, Any]) -> str:
    return f"/api/v1/projects/{project['id']}/budgets"


def member(people: ActorFactory, owner: Actor, org: dict[str, Any], role: str) -> Actor:
    if role == "owner":
        return owner
    email = f"{role}@acme.example"
    person = people(email)
    add_member(owner, org["id"], email, role)
    return person


def create_budget(actor: Actor, project: dict[str, Any], **body: Any) -> dict[str, Any]:
    response = actor.post(budgets_url(project), {"period": "daily", "limit_usd": "5", **body})
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def audit_events(engine: Engine, event: str) -> list[AuditEvent]:
    with Session(engine) as db:
        return list(db.scalars(select(AuditEvent).where(AuditEvent.event == event)))


# --- budgets --------------------------------------------------------------------------


def test_a_budget_is_created_listed_and_shows_its_current_period(
    owner: Actor, project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    created = create_budget(
        owner, project, period="monthly", limit_usd="12.50", alert_threshold_percent=75
    )

    listed = owner.get(budgets_url(project))

    assert listed.status_code == 200
    [budget] = listed.json()["data"]
    assert budget["id"] == created["id"]
    assert (budget["period"], budget["limit_usd"], budget["limit_mode"]) == (
        "monthly",
        "12.5",
        "hard",
    )
    current = budget["current"]
    first = clock().date().replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    assert current["period_start"] == first.isoformat()
    assert datetime.fromisoformat(current["resets_at"]) == datetime(
        following.year, following.month, 1, tzinfo=UTC
    )
    assert (current["spent_usd"], current["reserved_usd"], current["remaining_usd"]) == (
        "0",
        "0",
        "12.5",
    )
    assert current["alert_reached"] is False
    [event] = audit_events(engine, "budget.created")
    assert event.event_metadata["limit_usd"] == "12.5"


def test_the_current_period_reads_the_gateways_counters(
    owner: Actor, project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    budget = create_budget(owner, project, limit_usd="1.00", alert_threshold_percent=50)
    with Session(engine) as db:
        db.add(
            BudgetPeriod(
                budget_id=uuid.UUID(budget["id"]),
                period_start=clock().date(),
                org_id=uuid.UUID(project["organization_id"]),
                project_id=uuid.UUID(project["id"]),
                spent_usd=Decimal("0.40"),
                uncertain_usd=Decimal("0.10"),
                reserved_usd=Decimal("0.20"),
            )
        )
        db.commit()

    current = owner.get(budgets_url(project)).json()["data"][0]["current"]

    assert current["spent_usd"] == "0.4"
    assert current["uncertain_usd"] == "0.1"
    assert current["reserved_usd"] == "0.2"
    assert current["remaining_usd"] == "0.4"
    assert current["used_percent"] == "60"
    assert current["alert_reached"] is True
    assert current["exhausted"] is False


def test_before_any_reservation_the_period_shows_what_was_already_spent(
    owner: Actor, project: dict[str, Any], engine: Engine, clock: FakeClock
) -> None:
    org_id = uuid.UUID(project["organization_id"])
    project_id = uuid.UUID(project["id"])
    now = clock()
    with Session(engine) as db:
        request = InferenceRequest(
            request_id="req_spent_before",
            org_id=org_id,
            project_id=project_id,
            requested_model="tenax/auto",
            task_class="general",
            streamed=False,
            status="succeeded",
            attempt_count=1,
            cost_uncertain=False,
            started_at=now,
        )
        db.add(request)
        db.flush()
        attempt = UpstreamAttempt(
            org_id=org_id,
            project_id=project_id,
            request_id=request.id,
            ordinal=1,
            kind="initial",
            outcome="succeeded",
            alias="mock-ok",
            provider="mock",
            usage_status="reported",
            started_at=now,
        )
        db.add(attempt)
        db.flush()
        db.add(
            CostObservation(
                org_id=org_id,
                project_id=project_id,
                attempt_id=attempt.id,
                amount_usd=Decimal("0.25"),
                currency="USD",
                source="calculated_from_reported_usage",
                uncertain=False,
                observed_at=now,
            )
        )
        db.commit()

    created = create_budget(owner, project, limit_usd="1")

    assert created["current"]["spent_usd"] == "0.25"
    assert created["current"]["remaining_usd"] == "0.75"


def test_one_budget_per_period(owner: Actor, project: dict[str, Any]) -> None:
    create_budget(owner, project, period="daily")
    create_budget(owner, project, period="monthly")

    again = owner.post(budgets_url(project), {"period": "daily", "limit_usd": "9"})

    error_of(again, 409, "CONFLICT")


@pytest.mark.parametrize(
    ("field", "body"),
    [
        ("period", {"period": "weekly", "limit_usd": "1"}),
        ("limit_usd", {"period": "daily", "limit_usd": "0"}),
        ("limit_usd", {"period": "daily", "limit_usd": "-1"}),
        ("limit_usd", {"period": "daily", "limit_usd": "1.123456789"}),
        ("currency", {"period": "daily", "limit_usd": "1", "currency": "EUR"}),
        ("limit_mode", {"period": "daily", "limit_usd": "1", "limit_mode": "advisory"}),
        (
            "alert_threshold_percent",
            {"period": "daily", "limit_usd": "1", "alert_threshold_percent": 0},
        ),
        (
            "alert_threshold_percent",
            {"period": "daily", "limit_usd": "1", "alert_threshold_percent": 101},
        ),
    ],
)
def test_invalid_budgets_are_rejected_naming_the_field(
    owner: Actor, project: dict[str, Any], field: str, body: dict[str, Any]
) -> None:
    response = owner.post(budgets_url(project), body)

    error = error_of(response, 400, "INVALID_REQUEST")
    assert field in error["message"]


def test_a_budget_can_be_changed_and_deleted(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    budget = create_budget(owner, project)
    url = f"{budgets_url(project)}/{budget['id']}"

    changed = owner.patch(url, {"limit_usd": "7.5", "limit_mode": "soft"})
    unchanged = owner.patch(url, {"limit_usd": "7.5"})
    period_change = owner.patch(url, {"period": "monthly"})
    deleted = owner.delete(url)

    assert changed.status_code == 200
    assert (changed.json()["limit_usd"], changed.json()["limit_mode"]) == ("7.5", "soft")
    assert unchanged.status_code == 200
    error_of(period_change, 400, "INVALID_REQUEST")  # the period is fixed
    assert deleted.status_code == 204
    assert owner.get(budgets_url(project)).json()["data"] == []
    [update] = audit_events(engine, "budget.updated")
    assert update.event_metadata["before"]["limit_usd"] == "5"
    assert update.event_metadata["after"]["limit_mode"] == "soft"
    assert len(audit_events(engine, "budget.deleted")) == 1


@pytest.mark.parametrize(
    ("role", "can_read", "can_manage"),
    [
        ("owner", True, True),
        ("admin", True, True),
        ("engineer", True, False),
        ("analyst", True, False),
        ("viewer", False, False),
    ],
)
def test_roles_decide_who_reads_and_changes_budgets(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    role: str,
    can_read: bool,
    can_manage: bool,
) -> None:
    person = member(people, owner, org, role)
    target = create_budget(owner, project, period="monthly")
    url = f"{budgets_url(project)}/{target['id']}"

    listed = person.get(budgets_url(project))
    created = person.post(budgets_url(project), {"period": "daily", "limit_usd": "1"})
    changed = person.patch(url, {"limit_usd": "2"})
    deleted = person.delete(url)

    assert (listed.status_code == 200) is can_read
    assert (created.status_code == 201) is can_manage
    assert (changed.status_code == 200) is can_manage
    assert (deleted.status_code == 204) is can_manage
    for response in (listed, created, changed, deleted):
        if response.status_code >= 400:
            error_of(response, 403, "FORBIDDEN")


def test_another_organization_cannot_see_or_touch_a_budget(
    people: ActorFactory, owner: Actor, project: dict[str, Any]
) -> None:
    budget = create_budget(owner, project)
    outsider = people("outsider@elsewhere.example")
    rival_org = create_org(outsider, "Rival")
    rival_project = create_project(outsider, rival_org["id"], "Theirs")

    attempts = [
        outsider.get(budgets_url(project)),
        outsider.post(budgets_url(project), {"period": "monthly", "limit_usd": "1"}),
        outsider.patch(f"{budgets_url(project)}/{budget['id']}", {"limit_usd": "100"}),
        outsider.delete(f"{budgets_url(project)}/{budget['id']}"),
        # their own project, but the other project's budget id
        outsider.patch(f"{budgets_url(rival_project)}/{budget['id']}", {"limit_usd": "100"}),
        outsider.delete(f"{budgets_url(rival_project)}/{budget['id']}"),
    ]

    for response in attempts:
        error_of(response, 404, "NOT_FOUND")
    [still] = owner.get(budgets_url(project)).json()["data"]
    assert still["limit_usd"] == "5"


# --- key limits -----------------------------------------------------------------------


def keys_url(project: dict[str, Any]) -> str:
    return f"/api/v1/projects/{project['id']}/keys"


def create_key(actor: Actor, project: dict[str, Any]) -> dict[str, Any]:
    response = actor.post(keys_url(project), {"name": "ci"})
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


NO_LIMITS = {"rate_limit_rpm": None, "rate_limit_tpm": None, "max_concurrent_requests": None}


def test_a_key_has_no_limits_until_they_are_set(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    key = create_key(owner, project)
    url = f"{keys_url(project)}/{key['id']}/limits"
    limits = {"rate_limit_rpm": 60, "rate_limit_tpm": 50000, "max_concurrent_requests": 4}

    assert key["limits"] == NO_LIMITS
    response = owner.put(url, limits)
    listed = owner.get(keys_url(project)).json()["data"][0]
    cleared = owner.put(url, NO_LIMITS)

    assert response.status_code == 200
    assert response.json()["limits"] == limits
    assert listed["limits"] == limits
    assert cleared.json()["limits"] == NO_LIMITS
    events = audit_events(engine, "key.limits_updated")
    assert len(events) == 2
    assert events[0].event_metadata["after"] == limits
    assert key["secret"] not in str([e.event_metadata for e in events])


def test_a_rotation_keeps_the_keys_limits(owner: Actor, project: dict[str, Any]) -> None:
    key = create_key(owner, project)
    owner.put(f"{keys_url(project)}/{key['id']}/limits", {**NO_LIMITS, "rate_limit_rpm": 10})

    rotated = owner.post(f"{keys_url(project)}/{key['id']}/rotate", {"grace_seconds": 0})

    assert rotated.json()["limits"]["rate_limit_rpm"] == 10


@pytest.mark.parametrize(
    "body",
    [
        {"rate_limit_rpm": 0},
        {"rate_limit_tpm": -5},
        {"max_concurrent_requests": 0},
        {"rate_limit_rpm": 10, "burst": 5},
    ],
)
def test_invalid_limits_are_rejected(
    owner: Actor, project: dict[str, Any], body: dict[str, Any]
) -> None:
    key = create_key(owner, project)

    response = owner.put(f"{keys_url(project)}/{key['id']}/limits", body)

    error_of(response, 400, "INVALID_REQUEST")


def test_a_revoked_keys_limits_cannot_be_changed(owner: Actor, project: dict[str, Any]) -> None:
    key = create_key(owner, project)
    owner.delete(f"{keys_url(project)}/{key['id']}")

    response = owner.put(f"{keys_url(project)}/{key['id']}/limits", NO_LIMITS)

    error_of(response, 409, "CONFLICT")


@pytest.mark.parametrize(
    ("role", "allowed"),
    [("owner", True), ("admin", True), ("engineer", False), ("analyst", False), ("viewer", False)],
)
def test_only_owners_and_admins_set_key_limits(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    role: str,
    allowed: bool,
) -> None:
    person = member(people, owner, org, role)
    key = create_key(owner, project)

    response = person.put(f"{keys_url(project)}/{key['id']}/limits", NO_LIMITS)

    if allowed:
        assert response.status_code == 200
    else:
        error_of(response, 403, "FORBIDDEN")


def test_another_organization_cannot_change_a_keys_limits(
    people: ActorFactory, owner: Actor, project: dict[str, Any]
) -> None:
    key = create_key(owner, project)
    outsider = people("outsider@elsewhere.example")
    rival_project = create_project(outsider, create_org(outsider, "Rival")["id"], "Theirs")

    for url in (
        f"{keys_url(project)}/{key['id']}/limits",
        f"{keys_url(rival_project)}/{key['id']}/limits",
    ):
        error_of(outsider.put(url, {**NO_LIMITS, "rate_limit_rpm": 1}), 404, "NOT_FOUND")
    assert owner.get(keys_url(project)).json()["data"][0]["limits"] == NO_LIMITS


# --- deployment capacity and provider types --------------------------------------------


def make_provider(actor: Actor, org: dict[str, Any], **extra: Any) -> dict[str, Any]:
    response = actor.post(
        "/api/v1/providers",
        {
            "organization_id": org["id"],
            "name": extra.pop("name", "upstream"),
            "vendor": "mock",
            "base_url": "http://mock-llm:8090",
            **extra,
        },
    )
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def make_deployment(
    actor: Actor, org: dict[str, Any], provider: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    response = actor.post(
        "/api/v1/deployments",
        {
            "organization_id": org["id"],
            "provider_account_id": provider["id"],
            "name": "dep",
            "model_id": "mock-llm-1",
            "capabilities": {"chat": True},
            **extra,
        },
    )
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def test_an_anthropic_provider_account_can_be_registered(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org, provider_type="anthropic")

    assert provider["provider_type"] == "anthropic"


def test_an_unknown_provider_type_is_rejected(owner: Actor, org: dict[str, Any]) -> None:
    response = owner.post(
        "/api/v1/providers",
        {
            "organization_id": org["id"],
            "name": "x",
            "vendor": "mock",
            "base_url": "http://mock-llm:8090",
            "provider_type": "made_up",
        },
    )

    error_of(response, 400, "INVALID_REQUEST")


def test_deployment_capacity_is_declared_and_changed_without_a_new_profile(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    provider = make_provider(owner, org)
    created = make_deployment(owner, org, provider, max_concurrency=8, rate_limit_rpm=600)

    changed = owner.patch(f"/api/v1/deployments/{created['id']}", {"max_concurrency": None})

    assert (created["max_concurrency"], created["rate_limit_rpm"]) == (8, 600)
    assert changed.status_code == 200
    assert (changed.json()["max_concurrency"], changed.json()["rate_limit_rpm"]) == (None, 600)
    assert changed.json()["capability_version"] == created["capability_version"]
    [event] = audit_events(engine, "deployment.updated")
    assert event.event_metadata["changed"] == ["max_concurrency"]


@pytest.mark.parametrize("body", [{"max_concurrency": 0}, {"rate_limit_rpm": 0}])
def test_invalid_capacity_is_rejected(
    owner: Actor, org: dict[str, Any], body: dict[str, Any]
) -> None:
    provider = make_provider(owner, org)
    created = make_deployment(owner, org, provider)

    response = owner.patch(f"/api/v1/deployments/{created['id']}", body)

    error_of(response, 400, "INVALID_REQUEST")


def test_an_engineer_cannot_change_deployment_capacity(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    engineer = member(people, owner, org, "engineer")
    created = make_deployment(owner, org, make_provider(owner, org))

    response = engineer.patch(f"/api/v1/deployments/{created['id']}", {"max_concurrency": 1})

    error_of(response, 403, "FORBIDDEN")
