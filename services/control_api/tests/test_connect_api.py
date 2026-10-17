"""Providers, deployments and aliases over HTTP: credentials, catalog and who may touch them."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from tenax_security.vault import CredentialOpener, VaultError, credential_context

from app.connect import ProbeResult
from app.models import (
    AuditEvent,
    CapabilityProfile,
    Deployment,
    DeploymentHealth,
    ModelAlias,
    OutputTokenStat,
    Project,
    ProviderAccount,
    QualityGateResult,
    RateCard,
)
from tests.conftest import (
    Actor,
    ActorFactory,
    FakeProber,
    add_member,
    create_org,
    create_project,
    error_of,
)
from tests.factories import add_evaluation_set, add_result

SECRET = "sk-test-0123456789abcdef-WXYZ"
PROVIDERS = "/api/v1/providers"
DEPLOYMENTS = "/api/v1/deployments"


def make_provider(
    actor: Actor, org_id: str, name: str = "mock-llm", **extra: Any
) -> dict[str, Any]:
    body = {
        "organization_id": org_id,
        "name": name,
        "vendor": "mock",
        "base_url": "http://mock-llm:8090",
        **extra,
    }
    response = actor.post(PROVIDERS, body)
    assert response.status_code == 201, response.text
    out: dict[str, Any] = response.json()
    return out


def make_deployment(
    actor: Actor, org_id: str, provider_id: str, name: str = "mock-fast", **extra: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "organization_id": org_id,
        "provider_account_id": provider_id,
        "name": name,
        "model_id": "mock-llm-1",
        "capabilities": {"chat": True, "streaming": True, "system_messages": True},
        "context_window": 8192,
        "max_output_tokens": 2048,
        "rate_card": {"input_per_million": "0.15", "output_per_million": "0.60"},
        "latency_prior": {"ttfb_ms": 250, "ms_per_output_token": "6"},
        "reliability_prior": 0.97,
        "region": "eu-west",
        **extra,
    }
    response = actor.post(DEPLOYMENTS, body)
    assert response.status_code == 201, response.text
    out: dict[str, Any] = response.json()
    return out


@pytest.fixture
def owner(people: ActorFactory) -> Actor:
    return people("owner@acme.example")


@pytest.fixture
def org(owner: Actor) -> dict[str, Any]:
    return create_org(owner, "Acme")


# --- provider accounts and their credentials ------------------------------------------


def test_a_credential_is_accepted_and_never_returned(owner: Actor, org: dict[str, Any]) -> None:
    created = owner.post(
        PROVIDERS,
        {
            "organization_id": org["id"],
            "name": "openai-prod",
            "vendor": "openai",
            "base_url": "http://api.example.com",
            "secret": SECRET,
        },
    )

    assert created.status_code == 201
    body = created.json()
    assert body["has_credential"] is True
    assert body["credential_hint"] == "...WXYZ"  # the last four, and nothing more
    assert body["status"] == "pending"
    assert body["credential_key_id"] == "dev"
    for response in (
        created,
        owner.get(f"{PROVIDERS}/{body['id']}"),
        owner.get(f"{PROVIDERS}?organization_id={org['id']}"),
    ):
        assert SECRET not in response.text
        assert "secret" not in response.json() if isinstance(response.json(), dict) else True
    assert "secret_sealed" not in created.text


def test_the_stored_credential_is_sealed_and_opens_only_for_its_own_account(
    owner: Actor, org: dict[str, Any], engine: Engine, opener: CredentialOpener
) -> None:
    first = make_provider(owner, org["id"], "one", secret=SECRET)
    second = make_provider(owner, org["id"], "two", secret=SECRET)

    with Session(engine) as db:
        row = db.get(ProviderAccount, UUID(first["id"]))
        other = db.get(ProviderAccount, UUID(second["id"]))
        assert row is not None
        assert other is not None
        assert row.secret_sealed is not None
        assert SECRET.encode() not in row.secret_sealed
        assert row.secret_key_id == "dev"
        assert row.secret_last4 == "WXYZ"
        assert (
            opener.open(row.secret_sealed, context=credential_context(row.org_id, row.id)) == SECRET
        )
        # the same secret sealed twice is two different blobs, and neither opens as the other
        assert row.secret_sealed != other.secret_sealed
        with pytest.raises(VaultError):
            opener.open(row.secret_sealed, context=credential_context(row.org_id, other.id))


def test_the_secret_is_in_no_response_log_or_audit_record(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    owner.post(f"{PROVIDERS}/{provider['id']}/rotate-credential", {"secret": SECRET + "-v2"})

    with Session(engine) as db:
        audit = " ".join(str(e.event_metadata) + e.subject for e in db.scalars(select(AuditEvent)))
    assert SECRET not in audit
    assert "WXYZ" not in audit  # not even the hint


def test_a_short_secret_gets_no_hint(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org["id"], secret="short-key")

    assert provider["has_credential"] is True
    assert provider["credential_hint"] is None


def test_a_provider_may_have_no_credential(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org["id"])

    assert provider["has_credential"] is False
    assert provider["credential_hint"] is None


def test_an_empty_or_oversized_secret_is_refused_without_echo(
    owner: Actor, org: dict[str, Any]
) -> None:
    for secret in ("", "x" * 2000):
        response = owner.post(
            PROVIDERS,
            {
                "organization_id": org["id"],
                "name": "p",
                "vendor": "mock",
                "base_url": "http://mock-llm:8090",
                "secret": secret,
            },
        )
        error_of(response, 400, "INVALID_REQUEST")
        assert "xxxx" not in response.text


@pytest.mark.parametrize(
    ("url", "needle"),
    [
        ("http://evil.example.net", "allowlist"),
        ("http://169.254.169.254", "never an allowed"),
        ("http://user:pw@mock-llm:8090", "credentials"),
        ("ftp://mock-llm", "http and https"),
        ("http://mock-llm:8090/?x=1", "query"),
    ],
)
def test_the_endpoint_must_be_one_the_operator_has_approved(
    owner: Actor, org: dict[str, Any], url: str, needle: str
) -> None:
    response = owner.post(
        PROVIDERS,
        {"organization_id": org["id"], "name": "p", "vendor": "mock", "base_url": url},
    )

    error = error_of(response, 400, "INVALID_REQUEST")
    assert needle in error["message"]


def test_an_endpoint_cannot_be_changed_after_creation(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)

    response = owner.patch(
        f"{PROVIDERS}/{provider['id']}", {"base_url": "http://host.docker.internal:11434"}
    )

    error_of(response, 400, "INVALID_REQUEST")


def test_names_are_unique_within_an_organization_only(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    make_provider(owner, org["id"], "shared-name")
    error_of(
        owner.post(
            PROVIDERS,
            {
                "organization_id": org["id"],
                "name": "shared-name",
                "vendor": "mock",
                "base_url": "http://mock-llm:8090",
            },
        ),
        409,
        "CONFLICT",
    )

    other = people("other@globex.example")
    other_org = create_org(other, "Globex")
    assert make_provider(other, other_org["id"], "shared-name")["name"] == "shared-name"


def test_rotating_replaces_the_credential_without_changing_anything_else(
    owner: Actor, org: dict[str, Any], engine: Engine, opener: CredentialOpener, clock: Any
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    with Session(engine) as db:
        before = db.get(ProviderAccount, UUID(provider["id"]))
        assert before is not None
        old_blob = before.secret_sealed

    clock.advance(hours=1)
    response = owner.post(
        f"{PROVIDERS}/{provider['id']}/rotate-credential",
        {"secret": "sk-new-abcdef-1234567890-QRST"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["credential_hint"] == "...QRST"
    assert body["credential_rotated_at"] is not None
    assert SECRET not in response.text
    with Session(engine) as db:
        row = db.get(ProviderAccount, UUID(provider["id"]))
        assert row is not None
        assert row.secret_sealed != old_blob
        assert row.secret_sealed is not None
        opened = opener.open(row.secret_sealed, context=credential_context(row.org_id, row.id))
        assert opened == "sk-new-abcdef-1234567890-QRST"


def test_a_failed_account_becomes_pending_again_when_its_credential_is_replaced(
    owner: Actor, org: dict[str, Any], prober: FakeProber
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    prober.result = ProbeResult(ok=False, error_code="UPSTREAM_REJECTED_CREDENTIAL")
    assert owner.post(f"{PROVIDERS}/{provider['id']}/test").json()["status"] == "failed"

    rotated = owner.post(
        f"{PROVIDERS}/{provider['id']}/rotate-credential", {"secret": SECRET + "-fixed"}
    )

    assert rotated.json()["status"] == "pending"
    assert rotated.json()["last_error"] is None


def test_verification_records_the_outcome_with_a_safe_code(
    owner: Actor, org: dict[str, Any], prober: FakeProber, clock: Any
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)

    ok = owner.post(f"{PROVIDERS}/{provider['id']}/test")
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
    assert ok.json()["status"] == "active"
    assert prober.calls == [(org["id"], provider["id"])] or len(prober.calls) == 1
    fetched = owner.get(f"{PROVIDERS}/{provider['id']}").json()
    assert fetched["status"] == "active"
    assert fetched["last_verified_at"] is not None

    prober.result = ProbeResult(ok=False, latency_ms=None, error_code="UPSTREAM_UNREACHABLE")
    failed = owner.post(f"{PROVIDERS}/{provider['id']}/test")
    assert failed.json()["ok"] is False
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "UPSTREAM_UNREACHABLE"
    assert owner.get(f"{PROVIDERS}/{provider['id']}").json()["last_error"] == "UPSTREAM_UNREACHABLE"


def test_verification_is_a_503_when_the_gateway_cannot_be_asked(
    owner: Actor, org: dict[str, Any], prober: FakeProber
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    prober.unavailable = True

    response = owner.post(f"{PROVIDERS}/{provider['id']}/test")

    error = error_of(response, 503, "UNAVAILABLE")
    assert error["retryable"] is True
    assert owner.get(f"{PROVIDERS}/{provider['id']}").json()["status"] == "pending"


def test_a_disabled_account_is_not_probed_and_stays_disabled(
    owner: Actor, org: dict[str, Any], prober: FakeProber
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    assert owner.patch(f"{PROVIDERS}/{provider['id']}", {"status": "disabled"}).status_code == 200

    error_of(owner.post(f"{PROVIDERS}/{provider['id']}/test"), 409, "CONFLICT")
    assert prober.calls == []


def test_only_disabling_or_asking_for_reverification_can_be_set(
    owner: Actor, org: dict[str, Any]
) -> None:
    provider = make_provider(owner, org["id"])

    error_of(
        owner.patch(f"{PROVIDERS}/{provider['id']}", {"status": "active"}), 400, "INVALID_REQUEST"
    )
    renamed = owner.patch(f"{PROVIDERS}/{provider['id']}", {"name": "renamed"})
    assert renamed.json()["name"] == "renamed"
    reenabled = owner.patch(f"{PROVIDERS}/{provider['id']}", {"status": "pending"})
    assert reenabled.json()["status"] == "pending"


def test_a_provider_with_deployments_cannot_be_deleted(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    deployment = make_deployment(owner, org["id"], provider["id"])

    error_of(owner.delete(f"{PROVIDERS}/{provider['id']}"), 409, "CONFLICT")

    # once its deployments are deleted, the account (and its sealed credential) can go
    assert owner.delete(f"{DEPLOYMENTS}/{deployment['id']}").status_code == 204
    assert owner.delete(f"{PROVIDERS}/{provider['id']}").status_code == 204
    with Session(engine) as db:
        assert db.get(ProviderAccount, UUID(provider["id"])) is None
        assert db.get(Deployment, UUID(deployment["id"])) is None


def test_provider_changes_are_audited_without_the_secret(
    owner: Actor, org: dict[str, Any], engine: Engine, prober: FakeProber
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    owner.post(f"{PROVIDERS}/{provider['id']}/test")
    owner.post(f"{PROVIDERS}/{provider['id']}/rotate-credential", {"secret": SECRET + "x"})
    owner.delete(f"{PROVIDERS}/{provider['id']}")

    with Session(engine) as db:
        events = [e.event for e in db.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at))]
    assert {
        "provider.created",
        "provider.verified",
        "provider.credential_rotated",
        "provider.deleted",
    } <= set(events)


# --- roles ----------------------------------------------------------------------------


def test_roles_decide_who_may_see_and_change_providers(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    for email, role in (
        ("eng@acme.example", "engineer"),
        ("analyst@acme.example", "analyst"),
        ("viewer@acme.example", "viewer"),
    ):
        people(email)
        add_member(owner, org["id"], email, role)
    engineer = _login("eng@acme.example", people)
    analyst = _login("analyst@acme.example", people)
    viewer = _login("viewer@acme.example", people)

    # an engineer reads the account but cannot change it
    assert engineer.get(f"{PROVIDERS}/{provider['id']}").status_code == 200
    error_of(
        engineer.post(f"{PROVIDERS}/{provider['id']}/rotate-credential", {"secret": "x" * 20}),
        403,
        "FORBIDDEN",
    )
    error_of(engineer.post(f"{PROVIDERS}/{provider['id']}/test"), 403, "FORBIDDEN")
    error_of(engineer.delete(f"{PROVIDERS}/{provider['id']}"), 403, "FORBIDDEN")
    # analysts and viewers do not see provider accounts at all
    for lesser in (analyst, viewer):
        error_of(lesser.get(f"{PROVIDERS}/{provider['id']}"), 403, "FORBIDDEN")
        assert lesser.get(f"{PROVIDERS}?organization_id={org['id']}").json()["data"] == []
    # nobody but an owner or an administrator may create one
    body = {
        "organization_id": org["id"],
        "name": "x",
        "vendor": "mock",
        "base_url": "http://mock-llm:8090",
    }
    error_of(engineer.post(PROVIDERS, body), 403, "FORBIDDEN")


def _login(email: str, people: ActorFactory) -> Actor:
    actor = Actor(people._app, email)
    assert actor.login().status_code == 200
    return actor


# --- deployments ----------------------------------------------------------------------


def test_a_deployment_has_a_profile_a_price_and_declared_priors(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    provider = make_provider(owner, org["id"])

    deployment = make_deployment(owner, org["id"], provider["id"])

    assert deployment["capability_version"] == 1
    assert deployment["capabilities"] == {
        "chat": True,
        "streaming": True,
        "stream_usage": False,  # undeclared means unsupported
        "system_messages": True,
        "developer_role": False,
    }
    assert deployment["context_window"] == 8192
    assert deployment["rate_card"]["input_per_million"] == "0.15"
    assert deployment["rate_card"]["source"] == "admin_declared"
    assert deployment["rate_card"]["verified"] is False
    assert deployment["latency_prior"]["ttfb_ms"] == 250
    assert deployment["reliability_prior"] == 0.97
    assert deployment["last_health"] is None
    assert deployment["vendor"] == "mock"
    assert deployment["provider_name"] == "mock-llm"


def test_a_deployment_must_use_an_account_of_its_own_organization(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    other = people("other@globex.example")
    other_org = create_org(other, "Globex")
    theirs = make_provider(other, other_org["id"], "theirs")

    response = owner.post(
        DEPLOYMENTS,
        {
            "organization_id": org["id"],
            "provider_account_id": theirs["id"],
            "name": "borrowed",
            "model_id": "m",
            "capabilities": {"chat": True},
        },
    )

    error_of(response, 404, "NOT_FOUND")  # not "wrong organization": it simply is not there


def test_names_and_regions_are_validated(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org["id"])
    base = {
        "organization_id": org["id"],
        "provider_account_id": provider["id"],
        "model_id": "m",
        "capabilities": {"chat": True},
    }

    error_of(owner.post(DEPLOYMENTS, {**base, "name": "Has Caps"}), 400, "INVALID_REQUEST")
    error_of(
        owner.post(DEPLOYMENTS, {**base, "name": "ok", "region": "Not A Region"}),
        400,
        "INVALID_REQUEST",
    )
    error_of(
        owner.post(DEPLOYMENTS, {**base, "name": "ok", "reliability_prior": 1.5}),
        400,
        "INVALID_REQUEST",
    )
    error_of(
        owner.post(
            DEPLOYMENTS,
            {
                **base,
                "name": "ok",
                "rate_card": {"input_per_million": "-1", "output_per_million": "1"},
            },
        ),
        400,
        "INVALID_REQUEST",
    )
    make_deployment(owner, org["id"], provider["id"], "dup")
    error_of(owner.post(DEPLOYMENTS, {**base, "name": "dup"}), 409, "CONFLICT")


def test_changing_what_a_deployment_is_makes_a_new_profile_version(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])

    same = owner.patch(f"{DEPLOYMENTS}/{deployment['id']}", {"enabled": False, "region": "us-east"})
    assert same.json()["capability_version"] == 1  # operational changes do not invalidate evidence
    assert same.json()["enabled"] is False
    assert same.json()["region"] == "us-east"

    changed = owner.patch(
        f"{DEPLOYMENTS}/{deployment['id']}",
        {"capabilities": {"chat": True, "streaming": True, "developer_role": True}},
    )
    assert changed.json()["capability_version"] == 2
    assert changed.json()["capabilities"]["developer_role"] is True

    model = owner.patch(f"{DEPLOYMENTS}/{deployment['id']}", {"model_id": "mock-llm-2"})
    assert model.json()["capability_version"] == 3
    assert model.json()["model_id"] == "mock-llm-2"

    with Session(engine) as db:
        versions = sorted(
            db.scalars(
                select(CapabilityProfile.version).where(
                    CapabilityProfile.deployment_id == UUID(deployment["id"])
                )
            )
        )
    assert versions == [1, 2, 3]  # profiles are superseded, never edited


def test_an_unchanged_profile_does_not_bump_the_version(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])

    response = owner.patch(
        f"{DEPLOYMENTS}/{deployment['id']}",
        {
            "capabilities": {"chat": True, "streaming": True, "system_messages": True},
            "context_window": 8192,
            "model_id": "mock-llm-1",
        },
    )

    assert response.json()["capability_version"] == 1


def test_a_new_rate_card_supersedes_and_the_history_is_kept(
    owner: Actor, org: dict[str, Any], engine: Engine, clock: Any
) -> None:
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    clock.advance(days=3)
    assert owner.login().status_code == 200  # the session itself expired meanwhile

    updated = owner.patch(
        f"{DEPLOYMENTS}/{deployment['id']}",
        {
            "rate_card": {
                "input_per_million": "0.20",
                "output_per_million": "0.80",
                "source": "provider_list_price",
                "verified": True,
            }
        },
    )

    assert updated.json()["rate_card"]["input_per_million"] == "0.2"
    assert updated.json()["rate_card"]["verified"] is True
    with Session(engine) as db:
        rows = db.scalars(
            select(RateCard).where(RateCard.deployment_id == UUID(deployment["id"]))
        ).all()
    assert len(rows) == 2


def test_priors_and_timeouts_can_be_set_and_cleared(owner: Actor, org: dict[str, Any]) -> None:
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])

    set_ = owner.patch(
        f"{DEPLOYMENTS}/{deployment['id']}",
        {"timeouts": {"first_byte_seconds": 30, "request_deadline_seconds": 90}},
    )
    assert set_.json()["timeouts"]["first_byte_seconds"] == 30
    cleared = owner.patch(
        f"{DEPLOYMENTS}/{deployment['id']}", {"latency_prior": None, "reliability_prior": None}
    )
    assert cleared.json()["latency_prior"] is None
    assert cleared.json()["reliability_prior"] is None


def test_deployments_are_listed_per_organization_and_paginated(
    owner: Actor, org: dict[str, Any]
) -> None:
    provider = make_provider(owner, org["id"])
    for name in ("a", "b", "c"):
        make_deployment(owner, org["id"], provider["id"], name)

    page = owner.get(f"{DEPLOYMENTS}?organization_id={org['id']}&limit=2&offset=1").json()

    assert [d["name"] for d in page["data"]] == ["b", "c"]
    assert page["total"] == 3


def test_health_samples_follow_a_provider_test(
    owner: Actor, org: dict[str, Any], prober: FakeProber
) -> None:
    provider = make_provider(owner, org["id"], secret=SECRET)
    deployment = make_deployment(owner, org["id"], provider["id"])
    assert owner.get(f"{DEPLOYMENTS}/{deployment['id']}/health").json()["samples"] == []

    owner.post(f"{PROVIDERS}/{provider['id']}/test")
    prober.result = ProbeResult(ok=False, error_code="UPSTREAM_UNREACHABLE")
    owner.post(f"{PROVIDERS}/{provider['id']}/test")

    samples = owner.get(f"{DEPLOYMENTS}/{deployment['id']}/health").json()["samples"]
    assert [s["status"] for s in samples] == ["failed", "ok"]  # newest first
    assert samples[0]["error_code"] == "UPSTREAM_UNREACHABLE"
    assert (
        owner.get(f"{DEPLOYMENTS}/{deployment['id']}").json()["last_health"]["status"] == "failed"
    )


# --- aliases --------------------------------------------------------------------------


def _alias_url(project_id: str, alias: str = "") -> str:
    return f"/api/v1/projects/{project_id}/aliases" + (f"/{alias}" if alias else "")


def test_an_alias_maps_a_project_name_onto_deployments_in_priority_order(
    owner: Actor, org: dict[str, Any]
) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"])
    fast = make_deployment(owner, org["id"], provider["id"], "fast")
    cheap = make_deployment(owner, org["id"], provider["id"], "cheap")

    response = owner.put(
        _alias_url(project["id"], "support"),
        {
            "deployments": [
                {"deployment_id": cheap["id"], "priority": 1},
                {"deployment_id": fast["id"], "priority": 0},
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["alias"] == "support"
    assert [d["deployment_name"] for d in body["deployments"]] == ["fast", "cheap"]
    assert owner.get(_alias_url(project["id"])).json()["data"][0]["alias"] == "support"


def test_putting_an_alias_again_replaces_its_targets(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"])
    one = make_deployment(owner, org["id"], provider["id"], "one")
    two = make_deployment(owner, org["id"], provider["id"], "two")
    url = _alias_url(project["id"], "chat")
    owner.put(url, {"deployments": [{"deployment_id": one["id"]}]})

    replaced = owner.put(url, {"deployments": [{"deployment_id": two["id"]}]})

    assert [d["deployment_name"] for d in replaced.json()["deployments"]] == ["two"]
    with Session(engine) as db:
        assert len(db.scalars(select(ModelAlias)).all()) == 1


def test_an_alias_can_only_name_deployments_of_the_projects_organization(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    project = create_project(owner, org["id"])
    other = people("other@globex.example")
    other_org = create_org(other, "Globex")
    theirs = make_deployment(
        other, other_org["id"], make_provider(other, other_org["id"])["id"], "theirs"
    )

    response = owner.put(
        _alias_url(project["id"], "chat"), {"deployments": [{"deployment_id": theirs["id"]}]}
    )

    error_of(response, 404, "NOT_FOUND")
    assert owner.get(_alias_url(project["id"])).json()["data"] == []


def test_alias_names_and_targets_are_validated(owner: Actor, org: dict[str, Any]) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    target = {"deployment_id": deployment["id"]}

    error_of(
        owner.put(_alias_url(project["id"], "Has-Caps"), {"deployments": [target]}),
        400,
        "INVALID_REQUEST",
    )
    error_of(
        owner.put(_alias_url(project["id"], "ok"), {"deployments": []}), 400, "INVALID_REQUEST"
    )
    error_of(
        owner.put(_alias_url(project["id"], "ok"), {"deployments": [target, target]}),
        409,
        "CONFLICT",
    )


def test_two_projects_name_the_same_deployment_independently(
    owner: Actor, org: dict[str, Any]
) -> None:
    first = create_project(owner, org["id"], "First")
    second = create_project(owner, org["id"], "Second")
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    target = {"deployments": [{"deployment_id": deployment["id"]}]}

    owner.put(_alias_url(first["id"], "chat"), target)
    owner.put(_alias_url(second["id"], "assistant"), target)

    assert [a["alias"] for a in owner.get(_alias_url(first["id"])).json()["data"]] == ["chat"]
    assert [a["alias"] for a in owner.get(_alias_url(second["id"])).json()["data"]] == ["assistant"]


def test_an_alias_can_be_removed(owner: Actor, org: dict[str, Any]) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    url = _alias_url(project["id"], "chat")
    owner.put(url, {"deployments": [{"deployment_id": deployment["id"]}]})

    assert owner.delete(url).status_code == 204
    error_of(owner.delete(url), 404, "NOT_FOUND")
    assert owner.get(_alias_url(project["id"])).json()["data"] == []


def test_engineers_read_aliases_but_do_not_change_them(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    people("eng@acme.example")
    add_member(owner, org["id"], "eng@acme.example", "engineer")
    engineer = _login("eng@acme.example", people)

    assert engineer.get(_alias_url(project["id"])).status_code == 200
    error_of(
        engineer.put(
            _alias_url(project["id"], "chat"),
            {"deployments": [{"deployment_id": deployment["id"]}]},
        ),
        403,
        "FORBIDDEN",
    )


def test_a_deployment_added_to_a_project_through_an_alias_exists_in_the_catalog_facts(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    from app.connect import project_catalog_facts

    project = create_project(owner, org["id"])
    provider = make_provider(
        owner, org["id"], vendor="ollama", base_url="http://host.docker.internal:11434"
    )
    slow = make_deployment(owner, org["id"], provider["id"], "slow", region="local")
    quick = make_deployment(owner, org["id"], provider["id"], "quick", region="eu-west")
    owner.put(
        _alias_url(project["id"], "chat"),
        {
            "deployments": [
                {"deployment_id": slow["id"], "priority": 5},
                {"deployment_id": quick["id"], "priority": 1},
            ]
        },
    )

    with Session(engine) as db:
        facts = project_catalog_facts(db, __import__("uuid").UUID(project["id"]))

    assert facts.aliases == {"chat"}
    assert facts.provider_by_alias == {"chat": "ollama"}
    assert facts.region_by_alias == {"chat": "eu-west"}  # the lowest priority number is primary


def test_deployment_rows_exist_only_for_their_organization(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    provider = make_provider(owner, org["id"])
    make_deployment(owner, org["id"], provider["id"])

    with Session(engine) as db:
        deployment = db.scalars(select(Deployment)).one()
    assert str(deployment.org_id) == org["id"]


# --- deleting a deployment ------------------------------------------------------------


def _rows_of(db: Session, deployment_id: UUID) -> dict[str, int]:
    """How many rows of each kind belong to a deployment."""

    def count(model: Any) -> int:
        return (
            db.scalar(
                select(func.count()).select_from(model).where(model.deployment_id == deployment_id)
            )
            or 0
        )

    return {
        "capability profiles": count(CapabilityProfile),
        "rate cards": count(RateCard),
        "health samples": count(DeploymentHealth),
        "quality results": count(QualityGateResult),
        "output statistics": count(OutputTokenStat),
    }


def test_deleting_a_deployment_removes_what_belongs_to_it_and_nothing_else(
    owner: Actor, org: dict[str, Any], engine: Engine, prober: FakeProber
) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"], secret=SECRET)
    doomed = make_deployment(owner, org["id"], provider["id"], "doomed")
    kept = make_deployment(owner, org["id"], provider["id"], "kept")
    owner.post(f"{PROVIDERS}/{provider['id']}/test")  # a health sample for each deployment
    with Session(engine) as db:
        project_row = db.get(Project, UUID(project["id"]))
        assert project_row is not None
        evaluation_set = add_evaluation_set(db, project_row)
        for made in (doomed, kept):
            row = db.get(Deployment, UUID(made["id"]))
            assert row is not None
            add_result(db, project_row, evaluation_set, row, "0.97")
            db.add(
                OutputTokenStat(
                    project_id=project_row.id,
                    task_class="classify",
                    deployment_id=row.id,
                    org_id=project_row.org_id,
                    sample_count=7,
                    rolling_average=Decimal("120"),
                )
            )
        db.commit()
        everything = {name: 1 for name in _rows_of(db, UUID(doomed["id"]))}
        assert _rows_of(db, UUID(doomed["id"])) == everything
        assert _rows_of(db, UUID(kept["id"])) == everything

    assert owner.delete(f"{DEPLOYMENTS}/{doomed['id']}").status_code == 204

    error_of(owner.get(f"{DEPLOYMENTS}/{doomed['id']}"), 404, "NOT_FOUND")
    with Session(engine) as db:
        assert db.get(Deployment, UUID(doomed["id"])) is None
        assert _rows_of(db, UUID(doomed["id"])) == {name: 0 for name in everything}
        assert _rows_of(db, UUID(kept["id"])) == everything  # the other one is untouched
    assert owner.get(f"{DEPLOYMENTS}/{kept['id']}").status_code == 200
    # the name is free again
    assert make_deployment(owner, org["id"], provider["id"], "doomed")["name"] == "doomed"


def test_a_deployment_that_an_alias_uses_cannot_be_deleted(
    owner: Actor, org: dict[str, Any], engine: Engine
) -> None:
    project = create_project(owner, org["id"])
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    owner.put(
        _alias_url(project["id"], "chat"), {"deployments": [{"deployment_id": deployment["id"]}]}
    )

    error_of(owner.delete(f"{DEPLOYMENTS}/{deployment['id']}"), 409, "CONFLICT")
    assert owner.get(f"{DEPLOYMENTS}/{deployment['id']}").status_code == 200

    assert owner.delete(_alias_url(project["id"], "chat")).status_code == 204
    assert owner.delete(f"{DEPLOYMENTS}/{deployment['id']}").status_code == 204
    with Session(engine) as db:
        event = db.scalars(select(AuditEvent).where(AuditEvent.event == "deployment.deleted")).one()
    assert event.subject == f"deployment:{deployment['id']}"
    assert event.event_metadata == {"name": "mock-fast", "provider_account_id": provider["id"]}


def test_deleting_a_deployment_needs_the_permission_and_the_organization(
    people: ActorFactory, owner: Actor, org: dict[str, Any]
) -> None:
    provider = make_provider(owner, org["id"])
    deployment = make_deployment(owner, org["id"], provider["id"])
    people("eng@acme.example")
    add_member(owner, org["id"], "eng@acme.example", "engineer")
    engineer = _login("eng@acme.example", people)
    stranger = people("stranger@elsewhere.example")
    create_org(stranger, "Elsewhere")

    error_of(engineer.delete(f"{DEPLOYMENTS}/{deployment['id']}"), 403, "FORBIDDEN")
    error_of(stranger.delete(f"{DEPLOYMENTS}/{deployment['id']}"), 404, "NOT_FOUND")
    assert owner.get(f"{DEPLOYMENTS}/{deployment['id']}").status_code == 200
