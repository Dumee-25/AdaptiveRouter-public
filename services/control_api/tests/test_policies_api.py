"""Routing policies over HTTP: validate, publish, activate, roll back, default, observe mode.

The lifecycle itself is covered in ``test_policies.py``; these tests are about the
HTTP face: who may do what, what a document can name (only this project's
aliases), that an invalid document says which paths are wrong, and that nothing
is visible across organizations.
"""

from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.models import AuditEvent, RoutingPolicyVersion
from tests.conftest import (
    Actor,
    ActorFactory,
    add_member,
    create_org,
    create_project,
    error_of,
)


def document(
    name: str = "cheap-first", aliases: tuple[str, ...] = ("fast",), **routing: Any
) -> dict[str, Any]:
    """A minimal valid policy over ``aliases``."""
    return {
        "schema_version": 1,
        "name": name,
        "routing": {
            "strategy": "priority",
            "allowed_model_aliases": list(aliases),
            "priority_order": list(aliases),
            "output_token_estimate": {
                "source": "rolling_average",
                "min_samples": 5,
                "default_output_tokens": 100,
                "max_output_tokens_bound": 1024,
            },
            **routing,
        },
        "constraints": {
            "max_estimated_request_cost_usd": "1.00",
            "deadline_ms": 25000,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
        "reliability": {
            "max_total_attempts": 1,
            "retry_transient_statuses": [],
            "fallback_before_first_byte": False,
            "fallback_after_first_byte": False,
            "timeout_connect_ms": 3000,
            "timeout_first_byte_ms": 12000,
        },
    }


def catalog(owner: Actor, org_id: str, project_id: str, *aliases: str) -> None:
    """A mock provider, one deployment per alias, and the aliases in the project."""
    provider = owner.post(
        "/api/v1/providers",
        {
            "organization_id": org_id,
            "name": "mock-llm",
            "vendor": "mock",
            "base_url": "http://mock-llm:8090",
        },
    )
    assert provider.status_code == 201, provider.text
    for alias in aliases:
        deployed = owner.post(
            "/api/v1/deployments",
            {
                "organization_id": org_id,
                "provider_account_id": provider.json()["id"],
                "name": alias,
                "model_id": "mock-llm-1",
                "capabilities": {"chat": True, "streaming": True},
                "region": "eu-west",
                "rate_card": {"input_per_million": "0.1", "output_per_million": "0.4"},
            },
        )
        assert deployed.status_code == 201, deployed.text
        linked = owner.put(
            f"/api/v1/projects/{project_id}/aliases/{alias}",
            {"deployments": [{"deployment_id": deployed.json()["id"]}]},
        )
        assert linked.status_code == 200, linked.text


@pytest.fixture
def owner(people: ActorFactory) -> Actor:
    return people("owner@acme.example")


@pytest.fixture
def org(owner: Actor) -> dict[str, Any]:
    return create_org(owner, "Acme")


@pytest.fixture
def project(owner: Actor, org: dict[str, Any]) -> dict[str, Any]:
    made = create_project(owner, org["id"], "Support")
    catalog(owner, org["id"], made["id"], "fast", "cheap")
    return made


def base(project: dict[str, Any]) -> str:
    return f"/api/v1/projects/{project['id']}"


def publish(actor: Actor, project: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    response = actor.post(f"{base(project)}/policies", {"document": doc})
    assert response.status_code in (200, 201), response.text
    body: dict[str, Any] = response.json()
    return body


# --- validate ------------------------------------------------------------------------------


def test_a_valid_document_validates_and_nothing_is_stored(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    response = owner.post(f"{base(project)}/policies/validate", {"document": document()})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "errors": [], "warnings": []}
    with Session(engine) as db:
        assert db.scalars(select(RoutingPolicyVersion)).all() == []


def test_an_invalid_document_is_reported_with_paths_and_codes(
    owner: Actor, project: dict[str, Any]
) -> None:
    response = owner.post(
        f"{base(project)}/policies/validate", {"document": document(aliases=("fast", "ghost"))}
    )

    assert response.status_code == 200  # the answer is the report
    body = response.json()
    assert body["ok"] is False
    unknown = [issue for issue in body["errors"] if issue["code"] == "UNKNOWN_ALIAS"]
    assert [issue["path"] for issue in unknown] == ["routing.allowed_model_aliases"]


def test_a_document_cannot_name_another_organizations_alias(
    owner: Actor, project: dict[str, Any], people: ActorFactory
) -> None:
    rival = people("owner@rival.example")
    rival_org = create_org(rival, "Rival")
    rival_project = create_project(rival, rival_org["id"], "Theirs")
    catalog(rival, rival_org["id"], rival_project["id"], "secret-model")

    response = owner.post(
        f"{base(project)}/policies/validate",
        {"document": document(aliases=("fast", "secret-model"))},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is False  # to this project, that alias does not exist


# --- publish ---------------------------------------------------------------------------------


def test_publishing_adds_an_immutable_version_that_is_not_yet_serving(
    owner: Actor, project: dict[str, Any]
) -> None:
    response = owner.post(f"{base(project)}/policies", {"document": document()})

    assert response.status_code == 201
    body = response.json()
    assert (body["name"], body["version"], body["created"]) == ("cheap-first", 1, True)
    assert len(body["document_hash"]) == 64

    listed = owner.get(f"{base(project)}/policies").json()
    assert listed["default_policy"] is None
    (policy,) = listed["data"]
    assert policy["active_version"] is None  # published, not activated
    assert policy["latest_version"] == 1


def test_publishing_the_same_document_again_adds_nothing(
    owner: Actor, project: dict[str, Any]
) -> None:
    publish(owner, project, document())

    again = owner.post(f"{base(project)}/policies", {"document": document()})

    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["version"] == 1


def test_a_changed_document_is_the_next_version(owner: Actor, project: dict[str, Any]) -> None:
    publish(owner, project, document(aliases=("fast",)))

    second = publish(owner, project, document(aliases=("fast", "cheap")))

    assert second["version"] == 2


def test_an_invalid_document_is_refused_naming_where(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    broken = document()
    broken["routing"]["strategy"] = "telepathy"

    response = owner.post(f"{base(project)}/policies", {"document": broken})

    error = error_of(response, 400, "INVALID_REQUEST")
    assert "routing.strategy" in error["message"]
    assert "telepathy" not in error["message"]  # never echoes what was sent
    with Session(engine) as db:
        assert db.scalars(select(RoutingPolicyVersion)).all() == []


def test_unknown_fields_in_the_request_are_refused(owner: Actor, project: dict[str, Any]) -> None:
    response = owner.post(f"{base(project)}/policies", {"document": document(), "activate": True})

    error_of(response, 400, "INVALID_REQUEST")


# --- pointers --------------------------------------------------------------------------------


def test_activating_a_version_makes_it_the_one_in_force(
    owner: Actor, project: dict[str, Any]
) -> None:
    publish(owner, project, document())

    activated = owner.post(f"{base(project)}/policies/cheap-first/versions/1/activate")

    assert activated.status_code == 200
    assert activated.json()["active_version"] == 1
    assert activated.json()["versions"][0]["active"] is True


def test_the_default_policy_needs_an_active_version(owner: Actor, project: dict[str, Any]) -> None:
    publish(owner, project, document())

    early = owner.put(f"{base(project)}/default-policy", {"policy": "cheap-first"})
    owner.post(f"{base(project)}/policies/cheap-first/versions/1/activate")
    later = owner.put(f"{base(project)}/default-policy", {"policy": "cheap-first"})

    error_of(early, 409, "CONFLICT")
    assert later.status_code == 200
    assert later.json()["default_policy"] == "cheap-first"
    assert later.json()["data"][0]["default"] is True


def test_rolling_back_reactivates_the_previous_version(
    owner: Actor, project: dict[str, Any]
) -> None:
    publish(owner, project, document(aliases=("fast",)))
    publish(owner, project, document(aliases=("fast", "cheap")))
    owner.post(f"{base(project)}/policies/cheap-first/versions/2/activate")

    rolled = owner.post(f"{base(project)}/policies/cheap-first/rollback")

    assert rolled.status_code == 200
    assert rolled.json()["active_version"] == 1


def test_there_is_nothing_to_roll_back_to_from_the_first_version(
    owner: Actor, project: dict[str, Any]
) -> None:
    publish(owner, project, document())
    owner.post(f"{base(project)}/policies/cheap-first/versions/1/activate")

    response = owner.post(f"{base(project)}/policies/cheap-first/rollback")

    error_of(response, 409, "CONFLICT")


def test_unknown_policies_and_versions_are_not_found(owner: Actor, project: dict[str, Any]) -> None:
    publish(owner, project, document())

    error_of(owner.get(f"{base(project)}/policies/nope"), 404, "NOT_FOUND")
    error_of(owner.get(f"{base(project)}/policies/cheap-first/versions/9"), 404, "NOT_FOUND")
    error_of(
        owner.post(f"{base(project)}/policies/cheap-first/versions/9/activate"), 404, "NOT_FOUND"
    )
    error_of(owner.put(f"{base(project)}/default-policy", {"policy": "nope"}), 404, "NOT_FOUND")


def test_observe_mode_is_set_and_cleared(owner: Actor, project: dict[str, Any]) -> None:
    publish(owner, project, document("cheap-first"))
    publish(owner, project, document("fast-first", aliases=("cheap", "fast")))

    set_ = owner.put(f"{base(project)}/shadow-policy", {"policy": "fast-first", "version": 1})
    cleared = owner.delete(f"{base(project)}/shadow-policy")

    assert set_.status_code == 200
    assert set_.json()["shadow"] == {"policy": "fast-first", "version": 1}
    assert cleared.status_code == 200
    assert cleared.json()["shadow"] is None


def test_a_version_document_can_be_read_back_and_is_flagged(
    owner: Actor, project: dict[str, Any]
) -> None:
    publish(owner, project, document())
    owner.post(f"{base(project)}/policies/cheap-first/versions/1/activate")

    detail = owner.get(f"{base(project)}/policies/cheap-first/versions/1").json()

    assert detail["active"] is True
    assert detail["document"]["name"] == "cheap-first"
    assert detail["published_by"].startswith("user:")


def test_every_change_is_an_audit_event(
    owner: Actor, project: dict[str, Any], engine: Engine
) -> None:
    publish(owner, project, document())
    owner.post(f"{base(project)}/policies/cheap-first/versions/1/activate")
    owner.put(f"{base(project)}/default-policy", {"policy": "cheap-first"})

    with Session(engine) as db:
        events = [e.event for e in db.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at))]

    assert {"policy.published", "policy.activated", "policy.default_set"} <= set(events)


# --- who may do what ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "can_read", "can_validate", "can_publish"),
    [
        ("owner", True, True, True),
        ("admin", True, True, True),
        ("engineer", True, True, False),
        ("analyst", True, False, False),
        ("viewer", False, False, False),
    ],
)
def test_roles_decide_who_reads_validates_and_publishes(
    people: ActorFactory,
    owner: Actor,
    org: dict[str, Any],
    project: dict[str, Any],
    role: str,
    can_read: bool,
    can_validate: bool,
    can_publish: bool,
) -> None:
    person = owner
    if role != "owner":
        email = f"{role}@acme.example"
        person = people(email)  # the account exists before it is given a role
        add_member(owner, org["id"], email, role)

    read = person.get(f"{base(project)}/policies")
    validate = person.post(f"{base(project)}/policies/validate", {"document": document()})
    publish_ = person.post(f"{base(project)}/policies", {"document": document()})

    assert (read.status_code == 200) is can_read
    assert (validate.status_code == 200) is can_validate
    assert (publish_.status_code in (200, 201)) is can_publish
    for denied in (read, validate, publish_):
        if denied.status_code >= 400:
            error_of(denied, 403, "FORBIDDEN")


def test_an_engineer_cannot_move_pointers(
    people: ActorFactory, owner: Actor, org: dict[str, Any], project: dict[str, Any]
) -> None:
    engineer = people("engineer@acme.example")
    add_member(owner, org["id"], "engineer@acme.example", "engineer")
    publish(owner, project, document())

    activate = engineer.post(f"{base(project)}/policies/cheap-first/versions/1/activate")
    default = engineer.put(f"{base(project)}/default-policy", {"policy": "cheap-first"})
    shadow = engineer.put(f"{base(project)}/shadow-policy", {"policy": "cheap-first", "version": 1})

    for response in (activate, default, shadow):
        error_of(response, 403, "FORBIDDEN")


def test_another_organizations_project_is_not_found_for_every_route(
    people: ActorFactory, owner: Actor, project: dict[str, Any]
) -> None:
    publish(owner, project, document())
    outsider = people("outsider@elsewhere.example")
    root = base(project)

    attempts = [
        outsider.get(f"{root}/policies"),
        outsider.get(f"{root}/policies/cheap-first"),
        outsider.get(f"{root}/policies/cheap-first/versions/1"),
        outsider.post(f"{root}/policies/validate", {"document": document()}),
        outsider.post(f"{root}/policies", {"document": document()}),
        outsider.post(f"{root}/policies/cheap-first/versions/1/activate"),
        outsider.post(f"{root}/policies/cheap-first/rollback"),
        outsider.put(f"{root}/default-policy", {"policy": "cheap-first"}),
        outsider.put(f"{root}/shadow-policy", {"policy": "cheap-first", "version": 1}),
        outsider.delete(f"{root}/shadow-policy"),
    ]

    for response in attempts:
        error_of(response, 404, "NOT_FOUND")


def test_policies_are_per_project(
    owner: Actor, org: dict[str, Any], project: dict[str, Any]
) -> None:
    sibling = create_project(owner, org["id"], "Internal tools")
    publish(owner, project, document())

    other = owner.get(f"{base(sibling)}/policies").json()

    assert other["data"] == []
    error_of(owner.get(f"{base(sibling)}/policies/cheap-first"), 404, "NOT_FOUND")
