"""Organizations, members and projects over HTTP, with who may do what."""

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.models import AuditEvent
from tests.conftest import (
    ActorFactory,
    add_member,
    create_org,
    create_project,
    error_of,
)

# --- organizations --------------------------------------------------------------------


def test_creating_an_organization_makes_you_its_owner(people: ActorFactory) -> None:
    alice = people("alice@example.com")

    org = create_org(alice, "Acme")

    assert org["name"] == "Acme"
    assert org["role"] == "owner"
    assert org["status"] == "active"
    members = alice.get(f"/api/v1/organizations/{org['id']}/members").json()
    assert [(m["email"], m["role"]) for m in members["data"]] == [("alice@example.com", "owner")]


def test_you_see_only_your_own_organizations(people: ActorFactory) -> None:
    alice, bob = people("alice@example.com"), people("bob@example.com")
    create_org(alice, "Alice Inc")
    create_org(bob, "Bob Ltd")

    listing = alice.get("/api/v1/organizations").json()

    assert [o["name"] for o in listing["data"]] == ["Alice Inc"]
    assert listing["total"] == 1


def test_listing_is_paginated_and_bounded(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    for name in ("A", "B", "C"):
        create_org(alice, name)

    page = alice.get("/api/v1/organizations?limit=2&offset=1").json()

    assert [o["name"] for o in page["data"]] == ["B", "C"]
    assert (page["limit"], page["offset"], page["total"]) == (2, 1, 3)
    error_of(alice.get("/api/v1/organizations?limit=1000"), 400, "INVALID_REQUEST")


def test_an_organization_needs_a_name(people: ActorFactory) -> None:
    alice = people("alice@example.com")

    error_of(alice.post("/api/v1/organizations", {"name": "   "}), 400, "INVALID_REQUEST")
    error_of(alice.post("/api/v1/organizations", {}), 400, "INVALID_REQUEST")


# --- members --------------------------------------------------------------------------


def test_an_owner_adds_changes_and_removes_members(people: ActorFactory) -> None:
    alice, bob = people("alice@example.com"), people("bob@example.com")
    org = create_org(alice)
    base = f"/api/v1/organizations/{org['id']}/members"

    added = add_member(alice, org["id"], "bob@example.com", "viewer")
    assert added["role"] == "viewer"
    assert alice.get(base).json()["total"] == 2
    # the new member now sees the organization
    assert [o["name"] for o in bob.get("/api/v1/organizations").json()["data"]] == ["Acme"]

    changed = alice.patch(f"{base}/{bob.user_id}", {"role": "engineer"})
    assert changed.status_code == 200
    assert changed.json()["role"] == "engineer"

    assert alice.delete(f"{base}/{bob.user_id}").status_code == 204
    assert bob.get("/api/v1/organizations").json()["data"] == []


def test_adding_needs_an_existing_account_and_refuses_duplicates(people: ActorFactory) -> None:
    alice, _bob = people("alice@example.com"), people("bob@example.com")
    org = create_org(alice)
    base = f"/api/v1/organizations/{org['id']}/members"

    error_of(alice.post(base, {"email": "ghost@example.com", "role": "viewer"}), 404, "NOT_FOUND")
    add_member(alice, org["id"], "bob@example.com", "viewer")
    error_of(alice.post(base, {"email": "bob@example.com", "role": "viewer"}), 409, "CONFLICT")
    error_of(
        alice.post(base, {"email": "bob@example.com", "role": "emperor"}), 400, "INVALID_REQUEST"
    )


def test_the_last_owner_cannot_leave_or_be_demoted(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    org = create_org(alice)
    base = f"/api/v1/organizations/{org['id']}/members/{alice.user_id}"

    error_of(alice.patch(base, {"role": "admin"}), 409, "CONFLICT")
    error_of(alice.delete(base), 409, "CONFLICT")


def test_with_a_second_owner_the_first_may_step_down(people: ActorFactory) -> None:
    alice, bob = people("alice@example.com"), people("bob@example.com")
    org = create_org(alice)
    add_member(alice, org["id"], "bob@example.com", "owner")

    response = alice.patch(
        f"/api/v1/organizations/{org['id']}/members/{alice.user_id}", {"role": "admin"}
    )

    assert response.status_code == 200
    assert bob.get(f"/api/v1/organizations/{org['id']}").json()["role"] == "owner"


def test_an_administrator_manages_only_those_below_them(people: ActorFactory) -> None:
    owner, admin = people("owner@example.com"), people("admin@example.com")
    people("eng@example.com")
    org = create_org(owner)
    add_member(owner, org["id"], "admin@example.com", "admin")
    add_member(owner, org["id"], "eng@example.com", "engineer")
    base = f"/api/v1/organizations/{org['id']}/members"

    # may manage an engineer ...
    assert admin.patch(f"{base}/{_id_of(owner, base, 'eng@example.com')}", {"role": "analyst"})
    # ... may not mint another admin or an owner, nor touch the owner
    error_of(admin.post(base, {"email": "owner@example.com", "role": "admin"}), 403, "FORBIDDEN")
    error_of(admin.patch(f"{base}/{owner.user_id}", {"role": "viewer"}), 403, "FORBIDDEN")
    error_of(admin.delete(f"{base}/{owner.user_id}"), 403, "FORBIDDEN")
    error_of(admin.patch(f"{base}/{admin.user_id}", {"role": "owner"}), 403, "FORBIDDEN")


def _id_of(actor, base: str, email: str) -> str:  # type: ignore[no-untyped-def]
    members = actor.get(base).json()["data"]
    return next(m["user_id"] for m in members if m["email"] == email)  # type: ignore[no-any-return]


def test_lesser_roles_cannot_manage_members(people: ActorFactory) -> None:
    owner = people("owner@example.com")
    engineer, viewer = people("eng@example.com"), people("view@example.com")
    people("target@example.com")
    org = create_org(owner)
    add_member(owner, org["id"], "eng@example.com", "engineer")
    add_member(owner, org["id"], "view@example.com", "viewer")
    base = f"/api/v1/organizations/{org['id']}/members"

    error_of(
        engineer.post(base, {"email": "target@example.com", "role": "viewer"}), 403, "FORBIDDEN"
    )
    error_of(viewer.post(base, {"email": "target@example.com", "role": "viewer"}), 403, "FORBIDDEN")
    # a viewer cannot even list who is on the team
    error_of(viewer.get(base), 403, "FORBIDDEN")
    assert engineer.get(base).status_code == 200


def test_member_changes_are_audited(people: ActorFactory, engine: Engine) -> None:
    alice, bob = people("alice@example.com"), people("bob@example.com")
    org = create_org(alice)
    add_member(alice, org["id"], "bob@example.com", "viewer")
    alice.patch(f"/api/v1/organizations/{org['id']}/members/{bob.user_id}", {"role": "engineer"})
    alice.delete(f"/api/v1/organizations/{org['id']}/members/{bob.user_id}")

    with Session(engine) as db:
        rows = db.execute(
            select(AuditEvent.event, AuditEvent.actor).order_by(AuditEvent.occurred_at)
        ).all()

    events = [event for event, _ in rows]
    assert {"organization.created", "member.added", "member.role_changed", "member.removed"} <= set(
        events
    )
    assert {actor for _, actor in rows} == {f"user:{alice.user_id}"}


# --- projects -------------------------------------------------------------------------


def test_an_administrator_creates_a_project_with_a_task_class_whitelist(
    people: ActorFactory,
) -> None:
    alice = people("alice@example.com")
    org = create_org(alice)

    project = create_project(
        alice, org["id"], "Support", environment="production", task_classes=["classify", "extract"]
    )

    assert project["organization_id"] == org["id"]
    assert project["environment"] == "production"
    assert project["task_classes"] == ["general", "classify", "extract"]  # general is always there
    assert project["default_policy_id"] is None
    fetched = alice.get(f"/api/v1/projects/{project['id']}").json()
    assert fetched == project


def test_a_project_defaults_to_the_documented_task_classes(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    org = create_org(alice)

    project = create_project(alice, org["id"])

    assert project["task_classes"] == ["general", "summarize", "classify", "extract", "code"]
    assert project["environment"] == "development"


def test_task_class_names_are_validated(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    org = create_org(alice)

    for bad in (["auto"], ["Has Caps"], ["x" * 40], ["classify", "classify"], []):
        response = alice.post(
            "/api/v1/projects", {"organization_id": org["id"], "name": "P", "task_classes": bad}
        )
        error_of(response, 400, "INVALID_REQUEST")


def test_project_names_are_unique_within_an_organization_only(people: ActorFactory) -> None:
    alice, bob = people("alice@example.com"), people("bob@example.com")
    org_a, org_b = create_org(alice, "A"), create_org(bob, "B")
    create_project(alice, org_a["id"], "Support")

    error_of(
        alice.post("/api/v1/projects", {"organization_id": org_a["id"], "name": "Support"}),
        409,
        "CONFLICT",
    )
    assert create_project(bob, org_b["id"], "Support")["name"] == "Support"  # another tenant


def test_only_administrators_create_projects(people: ActorFactory) -> None:
    owner, engineer = people("owner@example.com"), people("eng@example.com")
    org = create_org(owner)
    add_member(owner, org["id"], "eng@example.com", "engineer")

    response = engineer.post("/api/v1/projects", {"organization_id": org["id"], "name": "P"})

    error_of(response, 403, "FORBIDDEN")


def test_the_organization_of_a_new_project_is_checked_against_memberships(
    people: ActorFactory,
) -> None:
    alice, bob = people("alice@example.com"), people("bob@example.com")
    bobs_org = create_org(bob, "Bob Ltd")

    # naming someone else's organization in the body is not a way in
    response = alice.post("/api/v1/projects", {"organization_id": bobs_org["id"], "name": "P"})

    error_of(response, 404, "NOT_FOUND")
    assert bob.get("/api/v1/projects").json()["total"] == 0


def test_members_of_any_role_can_read_projects(people: ActorFactory) -> None:
    owner, viewer = people("owner@example.com"), people("view@example.com")
    org = create_org(owner)
    project = create_project(owner, org["id"])
    add_member(owner, org["id"], "view@example.com", "viewer")

    assert viewer.get(f"/api/v1/projects/{project['id']}").status_code == 200
    listing = viewer.get(f"/api/v1/projects?organization_id={org['id']}").json()
    assert [p["id"] for p in listing["data"]] == [project["id"]]


def test_project_creation_is_audited(people: ActorFactory, engine: Engine) -> None:
    alice = people("alice@example.com")
    org = create_org(alice)
    project = create_project(alice, org["id"])

    with Session(engine) as db:
        event = db.scalar(select(AuditEvent).where(AuditEvent.event == "project.created"))

    assert event is not None
    assert str(event.project_id) == project["id"]
    assert event.subject == f"project:{project['id']}"
