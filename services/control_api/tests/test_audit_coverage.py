"""Every change made through the API is in the audit log (SPEC.md 13, AGENTS.md).

Two checks. The list below names, for every route that changes something, the audit event
it must write, or why it writes none; a new route that is not in the list fails the first
test, so whoever adds it decides. The second test then calls every route once, as an owner,
and checks that each wrote its event, in its own organization's log, without a secret.
"""

from collections.abc import Callable
from functools import partial
from typing import Any

import httpx2
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.models import AuditEvent
from tests import test_lab_api as lab_api
from tests.conftest import PASSWORD, ActorFactory
from tests.lab_support import FakeLabGateway
from tests.test_connect_api import SECRET
from tests.test_lab_api import Lab, evaluation_set, run_body, simulated
from tests.test_policies_api import document

# The Lab tests' fixtures: an app with a fake Lab gateway, and an organization with a
# catalog, a published policy and a member of every role.
app = lab_api.app
gateway = lab_api.gateway
lab = lab_api.lab

MUTATING = frozenset({"post", "put", "patch", "delete"})

# (method, path) -> the events of which at least one must be written, or why none is.
AUDITED: dict[tuple[str, str], frozenset[str] | str] = {
    ("POST", "/api/v1/auth/signup"): "an account with no organization yet, so no log to "
    "write to; joining one is member.added",
    ("POST", "/api/v1/auth/login"): "sign-in; a lock is auth.locked, and sessions are "
    "listed per person",
    ("POST", "/api/v1/auth/logout"): "ends the caller's own session only",
    ("POST", "/api/v1/auth/password"): frozenset({"auth.password_changed"}),
    ("POST", "/api/v1/organizations"): frozenset({"organization.created"}),
    ("POST", "/api/v1/organizations/{org_id}/members"): frozenset({"member.added"}),
    ("PATCH", "/api/v1/organizations/{org_id}/members/{user_id}"): frozenset(
        {"member.role_changed"}
    ),
    ("DELETE", "/api/v1/organizations/{org_id}/members/{user_id}"): frozenset({"member.removed"}),
    ("POST", "/api/v1/projects"): frozenset({"project.created"}),
    ("POST", "/api/v1/providers"): frozenset({"provider.created"}),
    ("PATCH", "/api/v1/providers/{provider_id}"): frozenset({"provider.updated"}),
    ("DELETE", "/api/v1/providers/{provider_id}"): frozenset({"provider.deleted"}),
    ("POST", "/api/v1/providers/{provider_id}/rotate-credential"): frozenset(
        {"provider.credential_rotated"}
    ),
    ("POST", "/api/v1/providers/{provider_id}/test"): frozenset(
        {"provider.verified", "provider.verification_failed"}
    ),
    ("POST", "/api/v1/deployments"): frozenset({"deployment.created"}),
    ("PATCH", "/api/v1/deployments/{deployment_id}"): frozenset({"deployment.updated"}),
    ("DELETE", "/api/v1/deployments/{deployment_id}"): frozenset({"deployment.deleted"}),
    ("PUT", "/api/v1/projects/{project_id}/aliases/{alias}"): frozenset(
        {"alias.created", "alias.updated"}
    ),
    ("DELETE", "/api/v1/projects/{project_id}/aliases/{alias}"): frozenset({"alias.deleted"}),
    ("POST", "/api/v1/projects/{project_id}/policies"): frozenset({"policy.published"}),
    ("POST", "/api/v1/projects/{project_id}/policies/validate"): "stores nothing",
    ("POST", "/api/v1/projects/{project_id}/policies/{name}/versions/{version}/activate"): (
        frozenset({"policy.activated"})
    ),
    ("POST", "/api/v1/projects/{project_id}/policies/{name}/rollback"): frozenset(
        {"policy.activated"}
    ),
    ("PUT", "/api/v1/projects/{project_id}/default-policy"): frozenset({"policy.default_set"}),
    ("PUT", "/api/v1/projects/{project_id}/shadow-policy"): frozenset({"policy.shadow_set"}),
    ("DELETE", "/api/v1/projects/{project_id}/shadow-policy"): frozenset({"policy.shadow_cleared"}),
    ("PUT", "/api/v1/projects/{project_id}/live-shadow"): frozenset({"live_shadow.approved"}),
    ("DELETE", "/api/v1/projects/{project_id}/live-shadow"): frozenset({"live_shadow.ended"}),
    ("POST", "/api/v1/projects/{project_id}/policies/{name}/canaries"): frozenset(
        {"canary.started"}
    ),
    ("PATCH", "/api/v1/projects/{project_id}/canaries/{canary_id}"): frozenset(
        {"canary.percent_changed"}
    ),
    ("POST", "/api/v1/projects/{project_id}/canaries/{canary_id}/promote"): frozenset(
        {"canary.promoted", "policy.activated"}
    ),
    ("POST", "/api/v1/projects/{project_id}/canaries/{canary_id}/stop"): frozenset(
        {"canary.stopped"}
    ),
    ("POST", "/api/v1/projects/{project_id}/keys"): frozenset({"key.created"}),
    ("POST", "/api/v1/projects/{project_id}/keys/{key_id}/rotate"): frozenset({"key.rotated"}),
    ("DELETE", "/api/v1/projects/{project_id}/keys/{key_id}"): frozenset({"key.revoked"}),
    ("PUT", "/api/v1/projects/{project_id}/keys/{key_id}/limits"): frozenset(
        {"key.limits_updated"}
    ),
    ("POST", "/api/v1/projects/{project_id}/budgets"): frozenset({"budget.created"}),
    ("PATCH", "/api/v1/projects/{project_id}/budgets/{budget_id}"): frozenset({"budget.updated"}),
    ("DELETE", "/api/v1/projects/{project_id}/budgets/{budget_id}"): frozenset({"budget.deleted"}),
    ("POST", "/api/v1/projects/{project_id}/lab/benchmarks"): frozenset(
        {"lab.benchmark_requested"}
    ),
    ("POST", "/api/v1/lab/benchmarks/{run_id}/rerun"): frozenset({"lab.benchmark_requested"}),
    ("POST", "/api/v1/projects/{project_id}/lab/playground"): frozenset({"lab.playground_called"}),
    ("POST", "/api/v1/projects/{project_id}/evaluation-sets"): frozenset(
        {"lab.evaluation_set_created"}
    ),
    ("PUT", "/api/v1/evaluation-sets/{set_id}/items"): frozenset({"lab.evaluation_set_versioned"}),
    ("DELETE", "/api/v1/evaluation-sets/{set_id}/items"): frozenset(
        {"lab.evaluation_items_purged"}
    ),
    ("POST", "/api/v1/evaluation-sets/{set_id}/runs"): frozenset({"lab.evaluation_run_requested"}),
}


def mutating_routes(app: FastAPI) -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method in MUTATING
    }


def test_every_route_that_changes_something_is_accounted_for(app: FastAPI) -> None:
    routes = mutating_routes(app)
    assert routes - AUDITED.keys() == set(), "a new route: say what it audits"
    assert AUDITED.keys() - routes == set(), "a route in the list no longer exists"


class Recorder:
    """Calls a route and collects the audit rows it wrote."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.seen: dict[tuple[str, str], list[AuditEvent]] = {}
        with Session(engine) as db:
            self.known = set(db.scalars(sa.select(AuditEvent.id)))

    def __call__(
        self, method: str, template: str, send: Callable[[], httpx2.Response], status: int = 0
    ) -> dict[str, Any]:
        response = send()
        assert response.status_code < 300 if status == 0 else response.status_code == status, (
            method,
            template,
            response.text,
        )
        with Session(self.engine) as db:
            rows = list(db.scalars(sa.select(AuditEvent).where(AuditEvent.id.not_in(self.known))))
            for row in rows:
                db.expunge(row)
        self.known.update(row.id for row in rows)
        self.seen.setdefault((method, template), []).extend(rows)
        body: dict[str, Any] = response.json() if response.content else {}
        return body


def test_each_change_writes_its_event_in_its_own_organization(
    app: FastAPI,
    lab: Lab,
    people: ActorFactory,
    engine: Engine,
    gateway: FakeLabGateway,
) -> None:
    owner, org_id, lab_project = lab.owner, lab.org_id, lab.project_id
    call = Recorder(engine)

    # Identity
    call("POST", "/api/v1/auth/signup", lambda: people.anonymous().signup())
    call("POST", "/api/v1/auth/login", lambda: owner.login())
    other = call(
        "POST", "/api/v1/organizations", lambda: owner.post("/api/v1/organizations", {"name": "B"})
    )
    project = call(
        "POST",
        "/api/v1/projects",
        lambda: owner.post("/api/v1/projects", {"organization_id": org_id, "name": "audited"}),
    )
    pid = project["id"]
    newcomer = people("newcomer@example.com")
    members = "/api/v1/organizations/{org_id}/members"
    call(
        "POST",
        members,
        lambda: owner.post(
            members.format(org_id=org_id), {"email": newcomer.email, "role": "engineer"}
        ),
    )
    member = f"{members}/{{user_id}}"
    url = member.format(org_id=org_id, user_id=newcomer.user_id)
    call("PATCH", member, lambda: owner.patch(url, {"role": "viewer"}))
    call("DELETE", member, lambda: owner.delete(url))

    # Connect
    providers = "/api/v1/providers"
    provider_body = {
        "organization_id": org_id,
        "vendor": "mock",
        "base_url": "http://mock-llm:8090",
    }
    provider = call(
        "POST", providers, lambda: owner.post(providers, {**provider_body, "name": "audited"})
    )
    spare_provider = call(
        "POST", providers, lambda: owner.post(providers, {**provider_body, "name": "spare"})
    )
    one = f"{providers}/{{provider_id}}"
    call(
        "POST",
        f"{one}/rotate-credential",
        lambda: owner.post(f"{providers}/{provider['id']}/rotate-credential", {"secret": SECRET}),
    )
    call("POST", f"{one}/test", lambda: owner.post(f"{providers}/{provider['id']}/test"))
    call("PATCH", one, lambda: owner.patch(f"{providers}/{spare_provider['id']}", {"name": "s2"}))
    call("DELETE", one, lambda: owner.delete(f"{providers}/{spare_provider['id']}"))

    deployments = "/api/v1/deployments"

    def deployment_body(name: str) -> dict[str, Any]:
        return {
            "organization_id": org_id,
            "provider_account_id": provider["id"],
            "name": name,
            "model_id": "mock-llm-1",
            "capabilities": {"chat": True, "streaming": True},
            "region": "eu-west",
            "rate_card": {"input_per_million": "0.1", "output_per_million": "0.4"},
        }

    used = call("POST", deployments, lambda: owner.post(deployments, deployment_body("fast")))
    spare = call("POST", deployments, lambda: owner.post(deployments, deployment_body("spare")))
    d_one = f"{deployments}/{{deployment_id}}"
    call("PATCH", d_one, lambda: owner.patch(f"{deployments}/{spare['id']}", {"enabled": False}))
    call("DELETE", d_one, lambda: owner.delete(f"{deployments}/{spare['id']}"))

    alias = "/api/v1/projects/{project_id}/aliases/{alias}"
    link = {"deployments": [{"deployment_id": used["id"]}]}
    for name in ("fast", "other", "spare", "fast"):  # created three times, then updated
        call(
            "PUT",
            alias,
            partial(owner.put, alias.format(project_id=pid, alias=name), link),
        )
    call("DELETE", alias, lambda: owner.delete(alias.format(project_id=pid, alias="spare")))

    # Policies
    base = f"/api/v1/projects/{pid}"
    policies = "/api/v1/projects/{project_id}/policies"
    call(
        "POST",
        f"{policies}/validate",
        lambda: owner.post(f"{base}/policies/validate", {"document": document(aliases=("fast",))}),
    )
    for aliases in (("fast",), ("fast", "other")):  # two versions, so one can roll back
        call(
            "POST",
            policies,
            partial(owner.post, f"{base}/policies", {"document": document(aliases=aliases)}),
        )
    activate = f"{policies}/{{name}}/versions/{{version}}/activate"
    for version in (1, 2):
        call(
            "POST",
            activate,
            partial(owner.post, f"{base}/policies/cheap-first/versions/{version}/activate"),
        )
    call(
        "POST",
        f"{policies}/{{name}}/rollback",
        lambda: owner.post(f"{base}/policies/cheap-first/rollback"),
    )
    project_t = "/api/v1/projects/{project_id}"
    call(
        "PUT",
        f"{project_t}/default-policy",
        lambda: owner.put(f"{base}/default-policy", {"policy": "cheap-first"}),
    )
    call(
        "PUT",
        f"{project_t}/shadow-policy",
        lambda: owner.put(f"{base}/shadow-policy", {"policy": "cheap-first", "version": 2}),
    )
    approval = {
        "sample_percent": 10,
        "daily_limit_usd": "1",
        "expires_in_days": 7,
        "confirm_billable": True,
        "confirm_content_sharing": True,
    }
    call("PUT", f"{project_t}/live-shadow", lambda: owner.put(f"{base}/live-shadow", approval))
    call("DELETE", f"{project_t}/live-shadow", lambda: owner.delete(f"{base}/live-shadow"))
    call("DELETE", f"{project_t}/shadow-policy", lambda: owner.delete(f"{base}/shadow-policy"))

    # Canaries: version 1 is active, and version 2 is stopped once and then promoted.
    start = f"{policies}/{{name}}/canaries"
    canary_t = f"{project_t}/canaries/{{canary_id}}"

    def start_canary() -> str:
        body = {"candidate_version": 2, "percent": 5}
        started = call(
            "POST", start, lambda: owner.post(f"{base}/policies/cheap-first/canaries", body)
        )
        return f"{base}/canaries/{started['id']}"

    first = start_canary()
    call("PATCH", canary_t, lambda: owner.patch(first, {"percent": 10}))
    call("POST", f"{canary_t}/stop", lambda: owner.post(f"{first}/stop"))
    second = start_canary()
    accept = {"accept_insufficient_evidence": True}
    call("POST", f"{canary_t}/promote", lambda: owner.post(f"{second}/promote", accept))

    # Keys and budgets
    keys = f"{project_t}/keys"
    key = call("POST", keys, lambda: owner.post(f"{base}/keys", {"name": "ci"}))
    key_one = f"{keys}/{{key_id}}"
    call(
        "PUT",
        f"{key_one}/limits",
        lambda: owner.put(
            f"{base}/keys/{key['id']}/limits",
            {"rate_limit_rpm": 60, "rate_limit_tpm": None, "max_concurrent_requests": None},
        ),
    )
    rotated = call(
        "POST",
        f"{key_one}/rotate",
        lambda: owner.post(f"{base}/keys/{key['id']}/rotate", {"grace_seconds": 0}),
    )
    call("DELETE", key_one, lambda: owner.delete(f"{base}/keys/{rotated['id']}"))
    budgets = f"{project_t}/budgets"
    budget = call(
        "POST",
        budgets,
        lambda: owner.post(f"{base}/budgets", {"period": "daily", "limit_usd": "5"}),
    )
    b_one = f"{budgets}/{{budget_id}}"
    call("PATCH", b_one, lambda: owner.patch(f"{base}/budgets/{budget['id']}", {"limit_usd": "6"}))
    call("DELETE", b_one, lambda: owner.delete(f"{base}/budgets/{budget['id']}"))

    # Lab, in the project the Lab fixture set up
    lab_base = f"/api/v1/projects/{lab_project}"
    run = call(
        "POST",
        f"{project_t}/lab/benchmarks",
        lambda: owner.post(f"{lab_base}/lab/benchmarks", simulated()),
    )
    call(
        "POST",
        "/api/v1/lab/benchmarks/{run_id}/rerun",
        lambda: owner.post(f"/api/v1/lab/benchmarks/{run['id']}/rerun", {}),
    )
    gateway.responder = lambda payload: "Hello."
    call(
        "POST",
        f"{project_t}/lab/playground",
        lambda: owner.post(
            f"{lab_base}/lab/playground",
            {
                "task_class": "general",
                "policy": "base",
                "messages": [{"role": "user", "content": "Hi."}],
                "max_tokens": 5,
            },
        ),
    )
    created = call(
        "POST",
        f"{project_t}/evaluation-sets",
        lambda: owner.post(f"{lab_base}/evaluation-sets", evaluation_set()),
    )
    scored = call(
        "POST",
        f"{project_t}/evaluation-sets",
        lambda: owner.post(f"{lab_base}/evaluation-sets", evaluation_set("scored")),
    )
    sets = "/api/v1/evaluation-sets/{set_id}"
    call(  # on the second set: a queued run holds its set still
        "POST",
        f"{sets}/runs",
        lambda: owner.post(f"/api/v1/evaluation-sets/{scored['id']}/runs", run_body(lab, "cheap")),
    )
    call(
        "PUT",
        f"{sets}/items",
        lambda: owner.put(
            f"/api/v1/evaluation-sets/{created['id']}/items",
            {"items": [{"input": "Where are you?", "expected": "other"}]},
        ),
    )
    call(
        "DELETE",
        f"{sets}/items",
        lambda: owner.delete(f"/api/v1/evaluation-sets/{created['id']}/items"),
    )

    # Last, so the owner's session is the one kept.
    call(
        "POST",
        "/api/v1/auth/password",
        lambda: owner.post(
            "/api/v1/auth/password",
            {"current_password": PASSWORD, "new_password": "a-different-password-0"},
        ),
    )
    call("POST", "/api/v1/auth/logout", lambda: owner.post("/api/v1/auth/logout"), status=204)

    assert call.seen.keys() == AUDITED.keys(), "every route is called once"
    for route, expected in AUDITED.items():
        events = {row.event for row in call.seen[route]}
        if isinstance(expected, str):
            assert events == set(), (route, events)
            continue
        assert events & expected, (route, events)
        assert events <= expected | {"auth.locked"}, (route, events)
        organizations = {str(row.org_id) for row in call.seen[route]}
        if route == ("POST", "/api/v1/organizations"):
            assert organizations == {other["id"]}  # the new organization's own log
        elif route == ("POST", "/api/v1/auth/password"):
            assert organizations == {org_id, other["id"]}  # each of the person's
        else:
            assert organizations == {org_id}, route
        for row in call.seen[route]:
            text = f"{row.subject} {row.event_metadata}"
            assert SECRET not in text
            assert PASSWORD not in text
            assert row.actor.startswith("user:"), row.actor


def test_a_change_that_fails_writes_nothing(
    app: FastAPI, lab: Lab, engine: Engine, people: ActorFactory
) -> None:
    """The event is in the change's transaction: refused or rolled back, it is not there."""
    call = Recorder(engine)
    for actor in (lab.viewer, lab.outsider):
        call(
            "POST",
            "/api/v1/projects/{project_id}/keys",
            partial(actor.post, f"/api/v1/projects/{lab.project_id}/keys", {"name": "x"}),
            status=403 if actor is lab.viewer else 404,
        )
    call(
        "POST",
        "/api/v1/projects/{project_id}/policies/{name}/rollback",
        lambda: lab.owner.post(f"/api/v1/projects/{lab.project_id}/policies/base/rollback"),
        status=409,
    )
    assert all(rows == [] for rows in call.seen.values()), call.seen
