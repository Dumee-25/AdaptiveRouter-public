"""Virtual API keys over HTTP: shown once, never stored, revocable, rotatable, tenant-scoped.

The gateway's side (a key is looked up on every request, so a revocation applies
at once) is tested in the gateway; here the contract is what this API stores and
reveals.
"""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from tenax_security.virtual_keys import hash_key, is_valid_key_format

from app.models import AuditEvent, VirtualApiKey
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


def keys_url(project: dict[str, Any]) -> str:
    return f"/api/v1/projects/{project['id']}/keys"


def create(actor: Actor, project: dict[str, Any], name: str = "ci", **extra: Any) -> dict[str, Any]:
    response = actor.post(keys_url(project), {"name": name, **extra})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# --- creating and showing once ---------------------------------------------------------------


def test_the_secret_is_in_the_creating_response_and_nowhere_after(
    owner: Actor, project: dict[str, Any]
) -> None:
    response = owner.post(keys_url(project), {"name": "ci"})

    assert response.status_code == 201
    body = response.json()
    secret = body["secret"]
    assert is_valid_key_format(secret)
    assert body["key_prefix"] == secret[:12]
    assert body["status"] == "active"
    assert body["scopes"] == ["inference"]
    assert body["last_used_at"] is None
    assert response.headers["cache-control"] == "no-store"

    for later in (owner.get(keys_url(project)), owner.get(f"{keys_url(project)}?status=active")):
        assert secret not in later.text
        assert "secret" not in later.text.replace('"key_prefix"', "")


def test_only_the_hash_of_the_key_is_stored(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    created = create(owner, project)

    with Session(engine) as db:
        row = db.scalars(select(VirtualApiKey)).one()

    assert row.key_hash == hash_key(created["secret"])
    assert created["secret"] not in {row.key_prefix, row.key_hash, row.name}
    assert str(row.id) == created["id"]


def test_a_development_project_issues_test_keys_and_a_production_one_live_keys(
    owner: Actor, org: dict[str, Any]
) -> None:
    development = create_project(owner, org["id"], "Dev", environment="development")
    production = create_project(owner, org["id"], "Prod", environment="production")

    assert create(owner, development)["secret"].startswith("tx_test_")
    assert create(owner, production)["secret"].startswith("tx_live_")


def test_two_keys_are_never_the_same(owner: Actor, project: dict[str, Any]) -> None:
    assert create(owner, project)["secret"] != create(owner, project)["secret"]


def test_an_expiry_must_be_in_the_future_and_carry_a_time_zone(
    owner: Actor, project: dict[str, Any], clock: FakeClock
) -> None:
    past = (clock.current - timedelta(days=1)).isoformat()
    naive = (clock.current + timedelta(days=1)).replace(tzinfo=None).isoformat()
    too_far = (clock.current + timedelta(days=366 * 6)).isoformat()
    fine = (clock.current + timedelta(days=30)).isoformat()

    for bad in (past, naive, too_far):
        error_of(
            owner.post(keys_url(project), {"name": "x", "expires_at": bad}), 400, "INVALID_REQUEST"
        )
    ok = owner.post(keys_url(project), {"name": "x", "expires_at": fine})

    assert ok.status_code == 201
    assert ok.json()["expires_at"] is not None


def test_unknown_scopes_and_fields_are_refused(owner: Actor, project: dict[str, Any]) -> None:
    for body in (
        {"name": "x", "scopes": ["admin"]},
        {"name": "x", "scopes": []},
        {"name": "x", "role": "owner"},
        {"name": ""},
    ):
        error_of(owner.post(keys_url(project), body), 400, "INVALID_REQUEST")


def test_a_project_cannot_hold_unbounded_active_keys(
    owner: Actor, project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.v1 import keys

    monkeypatch.setattr(keys, "MAX_ACTIVE_KEYS_PER_PROJECT", 2)
    first = create(owner, project, "a")
    create(owner, project, "b")

    error_of(owner.post(keys_url(project), {"name": "c"}), 409, "CONFLICT")
    owner.delete(f"{keys_url(project)}/{first['id']}")  # revoking makes room
    assert owner.post(keys_url(project), {"name": "c"}).status_code == 201


# --- listing ---------------------------------------------------------------------------------


def test_the_list_shows_status_and_hides_nothing_but_the_secret(
    owner: Actor, project: dict[str, Any], clock: FakeClock
) -> None:
    live = create(owner, project, "live")
    revoked = create(owner, project, "revoked")
    short = create(
        owner, project, "short", expires_at=(clock.current + timedelta(hours=1)).isoformat()
    )
    owner.delete(f"{keys_url(project)}/{revoked['id']}")
    clock.advance(hours=2)

    body = owner.get(keys_url(project)).json()

    statuses = {k["name"]: k["status"] for k in body["data"]}
    assert statuses == {"live": "active", "revoked": "revoked", "short": "expired"}
    assert body["total"] == 3
    only_active = owner.get(f"{keys_url(project)}?status=active").json()
    assert [k["id"] for k in only_active["data"]] == [live["id"]]
    assert short["id"] not in {k["id"] for k in only_active["data"]}


def test_the_list_is_paginated(owner: Actor, project: dict[str, Any]) -> None:
    for number in range(3):
        create(owner, project, f"key-{number}")

    page = owner.get(f"{keys_url(project)}?limit=2&offset=1").json()

    assert len(page["data"]) == 2
    assert (page["limit"], page["offset"], page["total"]) == (2, 1, 3)


# --- revoking and rotating ---------------------------------------------------------------------


def test_revoking_is_idempotent_and_keeps_the_first_time(
    owner: Actor, project: dict[str, Any], clock: FakeClock
) -> None:
    key = create(owner, project)
    first = owner.delete(f"{keys_url(project)}/{key['id']}")
    clock.advance(minutes=5)
    second = owner.delete(f"{keys_url(project)}/{key['id']}")

    assert first.status_code == 204
    assert second.status_code == 204
    listed = owner.get(keys_url(project)).json()["data"][0]
    assert listed["status"] == "revoked"
    assert listed["revoked_at"].startswith("2026-10-13T09:00")  # not moved by the second call


def test_rotation_issues_a_new_key_and_lets_the_old_one_run_out(
    owner: Actor, project: dict[str, Any], clock: FakeClock
) -> None:
    old = create(owner, project, "service")

    rotated = owner.post(f"{keys_url(project)}/{old['id']}/rotate", {"grace_seconds": 600})

    assert rotated.status_code == 201
    new = rotated.json()
    assert new["name"] == "service"
    assert new["secret"] != old["secret"]
    assert new["id"] != old["id"]
    assert rotated.headers["cache-control"] == "no-store"
    by_id = {k["id"]: k for k in owner.get(keys_url(project)).json()["data"]}
    assert by_id[old["id"]]["status"] == "active"  # still works during the grace period
    assert by_id[old["id"]]["expires_at"].startswith("2026-10-13T09:10")
    clock.advance(minutes=11)
    by_id = {k["id"]: k for k in owner.get(keys_url(project)).json()["data"]}
    assert by_id[old["id"]]["status"] == "expired"
    assert by_id[new["id"]]["status"] == "active"


def test_rotating_with_no_grace_revokes_the_old_key_at_once(
    owner: Actor, project: dict[str, Any]
) -> None:
    old = create(owner, project)

    owner.post(f"{keys_url(project)}/{old['id']}/rotate", {"grace_seconds": 0})

    states = {k["id"]: k["status"] for k in owner.get(keys_url(project)).json()["data"]}
    assert states[old["id"]] == "revoked"


def test_a_grace_period_never_extends_an_earlier_expiry(
    owner: Actor, project: dict[str, Any], clock: FakeClock
) -> None:
    old = create(owner, project, expires_at=(clock.current + timedelta(minutes=5)).isoformat())

    owner.post(f"{keys_url(project)}/{old['id']}/rotate", {"grace_seconds": 3600})

    listed = {k["id"]: k for k in owner.get(keys_url(project)).json()["data"]}
    assert listed[old["id"]]["expires_at"].startswith("2026-10-13T09:05")


def test_a_revoked_key_cannot_be_rotated(owner: Actor, project: dict[str, Any]) -> None:
    key = create(owner, project)
    owner.delete(f"{keys_url(project)}/{key['id']}")

    response = owner.post(f"{keys_url(project)}/{key['id']}/rotate", {})

    error_of(response, 409, "CONFLICT")


def test_key_events_are_audited_without_the_secret(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    created = create(owner, project)
    rotated = owner.post(f"{keys_url(project)}/{created['id']}/rotate", {"grace_seconds": 0}).json()
    owner.delete(f"{keys_url(project)}/{rotated['id']}")

    with Session(engine) as db:
        events = db.scalars(select(AuditEvent)).all()
    key_events = [e for e in events if e.event.startswith("key.")]

    assert {e.event for e in key_events} == {"key.created", "key.rotated", "key.revoked"}
    blob = repr([(e.subject, e.event_metadata) for e in key_events])
    assert created["secret"] not in blob
    assert rotated["secret"] not in blob


# --- who may do what ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "can_list", "can_create", "can_revoke"),
    [
        ("owner", True, True, True),
        ("admin", True, True, True),
        ("engineer", True, True, False),
        ("analyst", False, False, False),
        ("viewer", False, False, False),
    ],
)
def test_roles_decide_who_lists_creates_and_revokes(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    role: str,
    can_list: bool,
    can_create: bool,
    can_revoke: bool,
) -> None:
    person = owner
    if role != "owner":
        email = f"{role}@acme.example"
        person = people(email)
        add_member(owner, org["id"], email, role)
    target = create(owner, project, "target")

    listed = person.get(keys_url(project))
    created = person.post(keys_url(project), {"name": "mine"})
    revoked = person.delete(f"{keys_url(project)}/{target['id']}")

    assert (listed.status_code == 200) is can_list
    assert (created.status_code == 201) is can_create
    assert (revoked.status_code == 204) is can_revoke
    for response in (listed, created, revoked):
        if response.status_code >= 400:
            error_of(response, 403, "FORBIDDEN")


def test_an_engineer_can_create_a_key_but_not_rotate_one(
    people: ActorFactory, owner: Actor, org: dict[str, Any], project: dict[str, Any]
) -> None:
    engineer = people("engineer@acme.example")
    add_member(owner, org["id"], "engineer@acme.example", "engineer")
    target = create(owner, project)

    response = engineer.post(f"{keys_url(project)}/{target['id']}/rotate", {})

    error_of(response, 403, "FORBIDDEN")


def test_another_organization_cannot_see_or_touch_a_key(
    people: ActorFactory, owner: Actor, project: dict[str, Any]
) -> None:
    key = create(owner, project)
    outsider = people("outsider@elsewhere.example")
    rival_org = create_org(outsider, "Rival")
    rival_project = create_project(outsider, rival_org["id"], "Theirs")

    attempts = [
        outsider.get(keys_url(project)),
        outsider.post(keys_url(project), {"name": "x"}),
        outsider.delete(f"{keys_url(project)}/{key['id']}"),
        outsider.post(f"{keys_url(project)}/{key['id']}/rotate", {}),
        # their own project, but the other project's key id
        outsider.delete(f"{keys_url(rival_project)}/{key['id']}"),
        outsider.post(f"{keys_url(rival_project)}/{key['id']}/rotate", {}),
    ]

    for response in attempts:
        error_of(response, 404, "NOT_FOUND")
    still = owner.get(keys_url(project)).json()["data"]
    assert [k["status"] for k in still] == ["active"]  # nothing was changed
