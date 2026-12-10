"""The audit log over HTTP, and the permissions the sign-in "who am I" reports."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, update
from sqlalchemy.orm import Session

from app.identity.rbac import ROLE_PERMISSIONS, Role
from app.models import AuditEvent
from tests.conftest import (
    Actor,
    ActorFactory,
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


def events_url(org: dict[str, Any]) -> str:
    return f"/api/v1/organizations/{org['id']}/audit-events"


# --- the log -----------------------------------------------------------------------------------


def test_the_log_lists_what_happened_newest_first_with_who_did_it(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    project = create_project(owner, org["id"], "Support")
    key = owner.post(f"/api/v1/projects/{project['id']}/keys", {"name": "ci"})
    assert key.status_code == 201
    # The timestamp is the database's clock, and SQLite's has one-second resolution, so events
    # made in quick succession tie. Say which came first rather than depend on the speed of
    # the test (PostgreSQL's now() has microsecond resolution).
    started = datetime(2026, 1, 1, tzinfo=UTC)
    with Session(engine) as db:
        for minutes, name in enumerate(("organization.created", "project.created", "key.created")):
            db.execute(
                update(AuditEvent)
                .where(AuditEvent.event == name)
                .values(occurred_at=started + timedelta(minutes=minutes))
            )
        db.commit()

    body = owner.get(events_url(org)).json()

    names = [e["event"] for e in body["data"]]
    assert names == ["key.created", "project.created", "organization.created"]  # newest first
    created = next(e for e in body["data"] if e["event"] == "key.created")
    assert created["actor_label"] == "owner@acme.example"
    assert created["actor"].startswith("user:")
    assert created["project_name"] == "Support"
    assert body["total"] == len(body["data"])


def test_the_log_never_holds_a_secret(owner: Actor, org: dict[str, Any]) -> None:
    project = create_project(owner, org["id"], "Support")
    secret = owner.post(f"/api/v1/projects/{project['id']}/keys", {"name": "ci"}).json()["secret"]
    credential = "sk-test-0123456789abcdef-WXYZ"
    owner.post(
        "/api/v1/providers",
        {
            "organization_id": org["id"],
            "name": "p",
            "vendor": "openai",
            "base_url": "http://api.example.com",
            "secret": credential,
        },
    )

    text = owner.get(events_url(org)).text

    assert secret not in text
    assert credential not in text


def test_the_log_can_be_narrowed_and_paged(owner: Actor, org: dict[str, Any]) -> None:
    first = create_project(owner, org["id"], "First")
    create_project(owner, org["id"], "Second")
    for number in range(3):
        owner.post(f"/api/v1/projects/{first['id']}/keys", {"name": f"k{number}"})

    keys_only = owner.get(f"{events_url(org)}?event_prefix=key.").json()
    one_project = owner.get(f"{events_url(org)}?project_id={first['id']}").json()
    page = owner.get(f"{events_url(org)}?limit=2&offset=1").json()

    assert {e["event"] for e in keys_only["data"]} == {"key.created"}
    assert keys_only["total"] == 3
    assert {e["project_id"] for e in one_project["data"]} == {first["id"]}
    assert (page["limit"], page["offset"], len(page["data"])) == (2, 1, 2)


def test_a_prefix_is_a_prefix_not_a_pattern(owner: Actor, org: dict[str, Any]) -> None:
    create_project(owner, org["id"], "Support")

    body = owner.get(f"{events_url(org)}?event_prefix=project").json()

    assert body["total"] >= 1
    error_of(owner.get(f"{events_url(org)}?event_prefix=%25"), 400, "INVALID_REQUEST")


@pytest.mark.parametrize(
    ("role", "allowed"),
    [("owner", True), ("admin", True), ("engineer", False), ("analyst", False), ("viewer", False)],
)
def test_only_owners_and_admins_read_the_log(
    people: ActorFactory, owner: Actor, org: dict[str, Any], role: str, allowed: bool
) -> None:
    person = owner
    if role != "owner":
        email = f"{role}@acme.example"
        person = people(email)
        add_member(owner, org["id"], email, role)

    response = person.get(events_url(org))

    if allowed:
        assert response.status_code == 200
    else:
        error_of(response, 403, "FORBIDDEN")


def test_another_organizations_log_is_not_found(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    create_project(owner, org["id"], "Support")
    outsider = people("outsider@elsewhere.example")
    create_org(outsider, "Rival")

    error_of(outsider.get(events_url(org)), 404, "NOT_FOUND")


def test_the_log_shows_only_its_own_organizations_events(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    create_project(owner, org["id"], "Support")
    rival = people("rival@elsewhere.example")
    rival_org = create_org(rival, "Rival")
    create_project(rival, rival_org["id"], "Theirs")

    mine = owner.get(events_url(org)).json()
    theirs = rival.get(events_url(rival_org)).json()

    assert {e["subject"] for e in mine["data"]}.isdisjoint({e["subject"] for e in theirs["data"]})
    assert all(e["project_name"] != "Theirs" for e in mine["data"])


# --- permissions in /me -----------------------------------------------------------------------


@pytest.mark.parametrize("role", list(Role))
def test_me_reports_what_each_role_may_do(
    people: ActorFactory, owner: Actor, org: dict[str, Any], role: Role
) -> None:
    person = owner
    if role is not Role.OWNER:
        email = f"{role.value}@acme.example"
        person = people(email)
        add_member(owner, org["id"], email, role.value)

    memberships = person.get("/api/v1/me").json()["memberships"]

    (membership,) = [m for m in memberships if m["organization_id"] == org["id"]]
    assert membership["role"] == role.value
    assert membership["permissions"] == sorted(p.value for p in ROLE_PERMISSIONS[role])


def test_a_viewer_is_not_told_they_may_create_keys(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    viewer = people("viewer@acme.example")
    add_member(owner, org["id"], "viewer@acme.example", "viewer")

    (membership,) = viewer.get("/api/v1/me").json()["memberships"]

    assert "keys.create" not in membership["permissions"]
    assert "providers.manage" not in membership["permissions"]
    assert "org.read" in membership["permissions"]
