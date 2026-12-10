"""Cross-tenant negative tests for the management API (SPEC.md sections 18.3, 20).

Two organizations, each with an owner, a project and a member. Every request
below is made by one tenant naming the other's resources, and every one must be
indistinguishable from naming something that does not exist.
"""

import uuid
from dataclasses import dataclass

import pytest

from tests.conftest import Actor, ActorFactory, add_member, create_org, create_project, error_of


@dataclass
class Tenant:
    owner: Actor
    member: Actor
    org_id: str
    project_id: str


@pytest.fixture
def acme(people: ActorFactory) -> Tenant:
    owner, member = people("owner@acme.example"), people("member@acme.example")
    org = create_org(owner, "Acme")
    project = create_project(owner, org["id"], "Support")
    add_member(owner, org["id"], "member@acme.example", "engineer")
    return Tenant(owner, member, org["id"], project["id"])


@pytest.fixture
def globex(people: ActorFactory) -> Tenant:
    owner, member = people("owner@globex.example"), people("member@globex.example")
    org = create_org(owner, "Globex")
    project = create_project(owner, org["id"], "Search")
    add_member(owner, org["id"], "member@globex.example", "engineer")
    return Tenant(owner, member, org["id"], project["id"])


def test_another_tenants_organization_is_not_found(acme: Tenant, globex: Tenant) -> None:
    for caller in (acme.owner, acme.member):
        error_of(caller.get(f"/api/v1/organizations/{globex.org_id}"), 404, "NOT_FOUND")
        error_of(caller.get(f"/api/v1/organizations/{globex.org_id}/members"), 404, "NOT_FOUND")


def test_another_tenants_project_is_not_found(acme: Tenant, globex: Tenant) -> None:
    for caller in (acme.owner, acme.member):
        error_of(caller.get(f"/api/v1/projects/{globex.project_id}"), 404, "NOT_FOUND")


def test_a_foreign_resource_answers_exactly_like_a_missing_one(
    acme: Tenant, globex: Tenant
) -> None:
    foreign = acme.owner.get(f"/api/v1/projects/{globex.project_id}")
    missing = acme.owner.get(f"/api/v1/projects/{uuid.uuid4()}")

    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["code"] == missing.json()["error"]["code"]
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


def test_listings_contain_only_your_own_tenant(acme: Tenant, globex: Tenant) -> None:
    projects = acme.owner.get("/api/v1/projects").json()
    organizations = acme.owner.get("/api/v1/organizations").json()

    assert [p["id"] for p in projects["data"]] == [acme.project_id]
    assert [o["id"] for o in organizations["data"]] == [acme.org_id]
    # a filter naming the other tenant is just an empty page, not an error and not a leak
    filtered = acme.owner.get(f"/api/v1/projects?organization_id={globex.org_id}").json()
    assert filtered["data"] == []
    assert filtered["total"] == 0


def test_you_cannot_create_inside_another_tenant(acme: Tenant, globex: Tenant) -> None:
    response = acme.owner.post(
        "/api/v1/projects", {"organization_id": globex.org_id, "name": "Planted"}
    )

    error_of(response, 404, "NOT_FOUND")
    names = [p["name"] for p in globex.owner.get("/api/v1/projects").json()["data"]]
    assert names == ["Search"]


def test_you_cannot_change_another_tenants_team(acme: Tenant, globex: Tenant) -> None:
    base = f"/api/v1/organizations/{globex.org_id}/members"

    error_of(
        acme.owner.post(base, {"email": "owner@acme.example", "role": "owner"}), 404, "NOT_FOUND"
    )
    error_of(
        acme.owner.patch(f"{base}/{globex.member.user_id}", {"role": "viewer"}), 404, "NOT_FOUND"
    )
    error_of(acme.owner.delete(f"{base}/{globex.member.user_id}"), 404, "NOT_FOUND")
    members = globex.owner.get(base).json()
    assert {m["email"] for m in members["data"]} == {
        "owner@globex.example",
        "member@globex.example",
    }


def test_a_member_id_from_another_tenant_is_not_addressable_through_yours(
    acme: Tenant, globex: Tenant
) -> None:
    # your organization's URL with the other tenant's user id: that user is not your member
    base = f"/api/v1/organizations/{acme.org_id}/members"

    error_of(acme.owner.delete(f"{base}/{globex.owner.user_id}"), 404, "NOT_FOUND")
    error_of(
        acme.owner.patch(f"{base}/{globex.owner.user_id}", {"role": "viewer"}), 404, "NOT_FOUND"
    )


def test_a_user_in_both_tenants_has_the_role_of_each_in_each(acme: Tenant, globex: Tenant) -> None:
    # Acme's owner is made a viewer at Globex: strong in one, weak in the other.
    add_member(globex.owner, globex.org_id, "owner@acme.example", "viewer")

    acme_view = acme.owner.get(f"/api/v1/organizations/{acme.org_id}").json()
    globex_view = acme.owner.get(f"/api/v1/organizations/{globex.org_id}").json()
    create_at_globex = acme.owner.post(
        "/api/v1/projects", {"organization_id": globex.org_id, "name": "Nope"}
    )

    assert acme_view["role"] == "owner"
    assert globex_view["role"] == "viewer"
    error_of(create_at_globex, 403, "FORBIDDEN")  # a member, so told plainly; not a 404
    # and the project list now shows both, each under its own organization
    shown = {p["organization_id"] for p in acme.owner.get("/api/v1/projects").json()["data"]}
    assert shown == {acme.org_id, globex.org_id}


def test_removing_a_member_ends_their_access_at_once(acme: Tenant) -> None:
    assert acme.member.get(f"/api/v1/projects/{acme.project_id}").status_code == 200

    acme.owner.delete(f"/api/v1/organizations/{acme.org_id}/members/{acme.member.user_id}")

    error_of(acme.member.get(f"/api/v1/projects/{acme.project_id}"), 404, "NOT_FOUND")


def test_anonymous_callers_get_nothing_anywhere(acme: Tenant, people: ActorFactory) -> None:
    anonymous = people.anonymous()

    for url in (
        "/api/v1/me",
        "/api/v1/organizations",
        f"/api/v1/organizations/{acme.org_id}",
        f"/api/v1/organizations/{acme.org_id}/members",
        "/api/v1/projects",
        f"/api/v1/projects/{acme.project_id}",
    ):
        error_of(anonymous.get(url), 401, "UNAUTHORIZED")


# --- Connect: credentials, deployments and aliases ------------------------------------

SECRET = "sk-globex-0123456789abcdef-ZZZZ"


@pytest.fixture
def globex_catalog(globex: Tenant) -> dict[str, str]:
    from tests.test_connect_api import make_deployment, make_provider

    provider = make_provider(globex.owner, globex.org_id, "globex-llm", secret=SECRET)
    deployment = make_deployment(globex.owner, globex.org_id, provider["id"], "globex-fast")
    globex.owner.put(
        f"/api/v1/projects/{globex.project_id}/aliases/chat",
        {"deployments": [{"deployment_id": deployment["id"]}]},
    )
    return {"provider": provider["id"], "deployment": deployment["id"]}


def test_another_tenants_provider_account_is_not_found(
    acme: Tenant, globex: Tenant, globex_catalog: dict[str, str]
) -> None:
    pid = globex_catalog["provider"]
    for caller in (acme.owner, acme.member):
        error_of(caller.get(f"/api/v1/providers/{pid}"), 404, "NOT_FOUND")
    error_of(acme.owner.patch(f"/api/v1/providers/{pid}", {"status": "disabled"}), 404, "NOT_FOUND")
    error_of(
        acme.owner.post(f"/api/v1/providers/{pid}/rotate-credential", {"secret": "x" * 20}),
        404,
        "NOT_FOUND",
    )
    error_of(acme.owner.post(f"/api/v1/providers/{pid}/test"), 404, "NOT_FOUND")
    error_of(acme.owner.delete(f"/api/v1/providers/{pid}"), 404, "NOT_FOUND")
    # and nothing about it changed
    theirs = globex.owner.get(f"/api/v1/providers/{pid}").json()
    assert theirs["status"] == "pending"
    assert theirs["credential_hint"] == "...ZZZZ"


def test_provider_listings_never_include_another_tenants_accounts(
    acme: Tenant, globex: Tenant, globex_catalog: dict[str, str]
) -> None:
    listing = acme.owner.get("/api/v1/providers").json()
    explicit = acme.owner.get(f"/api/v1/providers?organization_id={globex.org_id}").json()

    assert listing["data"] == []
    assert explicit["data"] == []
    assert SECRET not in acme.owner.get("/api/v1/providers").text


def test_another_tenants_deployment_is_not_found(
    acme: Tenant, globex_catalog: dict[str, str]
) -> None:
    did = globex_catalog["deployment"]
    error_of(acme.owner.get(f"/api/v1/deployments/{did}"), 404, "NOT_FOUND")
    error_of(acme.owner.patch(f"/api/v1/deployments/{did}", {"enabled": False}), 404, "NOT_FOUND")
    error_of(acme.owner.get(f"/api/v1/deployments/{did}/health"), 404, "NOT_FOUND")
    assert acme.owner.get("/api/v1/deployments").json()["data"] == []


def test_you_cannot_attach_a_deployment_to_another_tenants_provider(
    acme: Tenant, globex_catalog: dict[str, str]
) -> None:
    response = acme.owner.post(
        "/api/v1/deployments",
        {
            "organization_id": acme.org_id,
            "provider_account_id": globex_catalog["provider"],
            "name": "stolen",
            "model_id": "m",
            "capabilities": {"chat": True},
        },
    )

    error_of(response, 404, "NOT_FOUND")


def test_aliases_are_not_reachable_across_tenants(
    acme: Tenant, globex: Tenant, globex_catalog: dict[str, str]
) -> None:
    base = f"/api/v1/projects/{globex.project_id}/aliases"

    error_of(acme.owner.get(base), 404, "NOT_FOUND")
    error_of(
        acme.owner.put(
            f"{base}/planted", {"deployments": [{"deployment_id": globex_catalog["deployment"]}]}
        ),
        404,
        "NOT_FOUND",
    )
    error_of(acme.owner.delete(f"{base}/chat"), 404, "NOT_FOUND")
    names = [a["alias"] for a in globex.owner.get(base).json()["data"]]
    assert names == ["chat"]


def test_your_alias_cannot_point_at_another_tenants_deployment(
    acme: Tenant, globex_catalog: dict[str, str]
) -> None:
    response = acme.owner.put(
        f"/api/v1/projects/{acme.project_id}/aliases/mine",
        {"deployments": [{"deployment_id": globex_catalog["deployment"]}]},
    )

    error_of(response, 404, "NOT_FOUND")
    assert acme.owner.get(f"/api/v1/projects/{acme.project_id}/aliases").json()["data"] == []
