import json
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from tenax_security.lab_data import item_context, lab_opener_from_config, lab_sealer_from_config
from tenax_security.vault import (
    CredentialOpener,
    CredentialSealer,
    VaultError,
    credential_context,
    opener_from_config,
    sealer_from_config,
)
from tenax_security.virtual_keys import hash_key

from app import policies
from app.identity.passwords import PasswordService
from app.models import (
    AliasDeployment,
    CapabilityProfile,
    Deployment,
    EvaluationItem,
    EvaluationSet,
    ModelAlias,
    Organization,
    OrganizationMembership,
    Project,
    ProviderAccount,
    QualityGateResult,
    RateCard,
    RoutingPolicy,
    RoutingPolicyVersion,
    User,
    VirtualApiKey,
)
from app.seed import (
    DEV_ORG_ID,
    DEV_PROJECT_ID,
    DEV_TASK_CLASSES,
    SEED_DATA,
    SeedOptions,
    SeedSummary,
    deployment_id,
    run,
)
from app.seed import seed_dev_data as _seed_dev_data
from app.settings import Settings

DEV_KEY = "tx_test_dev_only_key_for_local_use_0000000000000000000"
ADMIN_EMAIL = "dev@tenax.local"
ADMIN_PASSWORD = "dev-only-admin-password"
MOCK_KEY = "dev-mock-provider-key-0123456789"
LAB_SEALER = lab_sealer_from_config(
    public_keys_json=None,
    active_key_id=None,
    dev_secret="test-only-placeholder",
    allow_dev_key=True,
)


def seed_dev_data(*args: Any, **kwargs: Any) -> SeedSummary:
    """The seed as the Compose job runs it: with Lab data keys (development ones here)."""
    kwargs.setdefault("lab_sealer", LAB_SEALER)
    return _seed_dev_data(*args, **kwargs)


@pytest.fixture
def sealer() -> CredentialSealer:
    return sealer_from_config(
        public_keys_json=None, active_key_id=None, dev_secret="test-placeholder", allow_dev_key=True
    )


@pytest.fixture
def opener() -> CredentialOpener:
    return opener_from_config(
        private_keys_json=None, dev_secret="test-placeholder", allow_dev_key=True
    )


@pytest.fixture
def passwords() -> PasswordService:
    return PasswordService(time_cost=1, memory_kib=8, parallelism=1)


def options(**overrides: object) -> SeedOptions:
    values: dict[str, object] = {
        "api_key": DEV_KEY,
        "admin_email": ADMIN_EMAIL,
        "admin_password": ADMIN_PASSWORD,
        "credentials": {"dev_mock_provider_key": MOCK_KEY},
    }
    return SeedOptions(**{**values, **overrides})  # type: ignore[arg-type]


def count(engine: Engine, model: type) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


# --- the organization, project and key ------------------------------------------------


def test_seed_creates_the_org_project_and_key(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    summary = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    assert summary.created_key is True
    assert (summary.org_id, summary.project_id) == (DEV_ORG_ID, DEV_PROJECT_ID)
    with Session(engine) as session:
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        assert project.org_id == DEV_ORG_ID
        assert project.environment == "development"
        assert project.task_classes == DEV_TASK_CLASSES
        key = session.scalar(select(VirtualApiKey))
        assert key is not None
        assert key.key_hash == hash_key(DEV_KEY)
        assert key.project_id == DEV_PROJECT_ID
        assert key.scopes == ["inference"]
        assert key.revoked_at is None


def test_the_plaintext_key_is_never_stored(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    with Session(engine) as session:
        key = session.scalar(select(VirtualApiKey))
        assert key is not None
        stored = " ".join(
            str(value) for value in (key.name, key.key_prefix, key.key_hash, key.scopes)
        )
    assert DEV_KEY not in stored
    assert key.key_prefix == DEV_KEY[:12]


def test_seed_is_idempotent(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    before = {
        model: count(engine, model)
        for model in (
            Organization,
            Project,
            VirtualApiKey,
            ProviderAccount,
            Deployment,
            ModelAlias,
            AliasDeployment,
            CapabilityProfile,
            RateCard,
            RoutingPolicyVersion,
            QualityGateResult,
            User,
            OrganizationMembership,
        )
    }

    second = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    assert second.created_key is False
    assert (second.provider_accounts, second.deployments, second.evaluation_results) == (0, 0, 0)
    assert second.created_admin is False
    for model, expected in before.items():
        assert count(engine, model) == expected, model


def test_a_different_key_is_added_not_swapped(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    other = "tx_test_another_dev_only_key_0000000000000000000"
    seed_dev_data(engine, options(api_key=other), sealer=sealer, passwords=passwords)

    assert count(engine, VirtualApiKey) == 2
    assert count(engine, Project) == 1


def test_an_invalid_key_is_refused(engine: Engine, sealer: CredentialSealer) -> None:
    with pytest.raises(ValueError, match="not a valid virtual key"):
        seed_dev_data(engine, options(api_key="not-a-key"), sealer=sealer)

    assert count(engine, Organization) == 0


# --- the development administrator ----------------------------------------------------


def test_the_administrator_is_an_owner_who_can_sign_in(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    summary = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    assert (summary.admin_email, summary.created_admin) == (ADMIN_EMAIL, True)
    with Session(engine) as session:
        user = session.scalars(select(User)).one()
        membership = session.scalars(select(OrganizationMembership)).one()
        assert user.email == ADMIN_EMAIL
        assert passwords.verify(user.password_hash, ADMIN_PASSWORD)
        assert ADMIN_PASSWORD not in user.password_hash
        assert (membership.org_id, membership.user_id, membership.role) == (
            DEV_ORG_ID,
            user.id,
            "owner",
        )


def test_without_a_password_no_account_is_created(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    summary = seed_dev_data(
        engine, options(admin_password=None), sealer=sealer, passwords=passwords
    )

    assert summary.admin_email is None
    assert count(engine, User) == 0


def test_reseeding_does_not_reset_a_changed_password(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    with Session(engine) as session, session.begin():
        user = session.scalars(select(User)).one()
        user.password_hash = passwords.hash("a password the operator chose")

    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    with Session(engine) as session:
        user = session.scalars(select(User)).one()
        assert passwords.verify(user.password_hash, "a password the operator chose")
        assert not passwords.verify(user.password_hash, ADMIN_PASSWORD)


# --- the catalog ----------------------------------------------------------------------


def test_seed_registers_accounts_deployments_and_one_alias_each(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    summary = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    assert (summary.provider_accounts, summary.deployments) == (3, 18)
    with Session(engine) as session:
        names = set(session.scalars(select(Deployment.name)))
        aliases = set(session.scalars(select(ModelAlias.alias)))
        assert {"mock-economy", "mock-fast", "mock-premium", "local", "mock-ok"} <= names
        assert aliases == names  # an alias of the deployment's own name
        local = session.scalars(select(Deployment).where(Deployment.name == "local")).one()
        provider = session.get(ProviderAccount, local.provider_account_id)
        assert provider is not None
        assert provider.vendor == "ollama"
        assert local.request_deadline_seconds == 120
        # the mock upstream's Anthropic-style endpoint, through the native adapter
        claude = session.scalars(select(Deployment).where(Deployment.name == "mock-claude")).one()
        claude_account = session.get(ProviderAccount, claude.provider_account_id)
        assert claude_account is not None
        assert (claude_account.provider_type, claude_account.vendor) == ("anthropic", "mock")
        assert provider.provider_type == "openai_compatible"
        # every deployment has a profile and a declared price
        assert count(engine, CapabilityProfile) == 18
        assert count(engine, RateCard) == 18
        rate = session.scalars(select(RateCard).where(RateCard.deployment_id == local.id)).one()
        assert rate.source == "admin_declared"
        assert rate.verified is False
        assert rate.input_per_million == Decimal("0.020000")


def test_the_development_credential_is_sealed_and_opens_only_for_its_account(
    engine: Engine,
    sealer: CredentialSealer,
    opener: CredentialOpener,
    passwords: PasswordService,
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    with Session(engine) as session:
        mock = session.scalars(
            select(ProviderAccount).where(ProviderAccount.name == "mock-llm")
        ).one()
        ollama = session.scalars(
            select(ProviderAccount).where(ProviderAccount.name == "local-ollama")
        ).one()

        assert mock.secret_sealed is not None
        assert MOCK_KEY.encode() not in mock.secret_sealed
        assert mock.secret_last4 == MOCK_KEY[-4:]
        assert (
            opener.open(mock.secret_sealed, context=credential_context(DEV_ORG_ID, mock.id))
            == MOCK_KEY
        )
        # the same blob does not open as another account's
        with pytest.raises(VaultError, match="could not be opened"):
            opener.open(mock.secret_sealed, context=credential_context(DEV_ORG_ID, ollama.id))
        # a local model server needs no credential
        assert ollama.secret_sealed is None
        assert ollama.secret_last4 is None


def test_accounts_are_active_but_unverified(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    with Session(engine) as session:
        for account in session.scalars(select(ProviderAccount)):
            assert account.status == "active"
            assert account.last_verified_at is None  # no probe has happened


def test_reseeding_does_not_undo_an_operators_catalog_change(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    with Session(engine) as session, session.begin():
        deployment = session.get(Deployment, deployment_id("mock-fast"))
        assert deployment is not None
        deployment.enabled = False
        deployment.model_id = "something-else"

    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    with Session(engine) as session:
        deployment = session.get(Deployment, deployment_id("mock-fast"))
        assert deployment is not None
        assert (deployment.enabled, deployment.model_id) == (False, "something-else")


# --- policies and evidence ------------------------------------------------------------


def test_seed_publishes_activates_and_points_the_project_at_its_policies(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    summary = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    assert set(summary.policies) == {
        "balanced-support",
        "cheapest",
        "fastest",
        "escalation",
        "failover",
        "quality-gated",
        "quality-confident",
        "labels-cheapest",
    }
    with Session(engine) as session:
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        default = session.get(RoutingPolicy, project.default_policy_id)
        assert default is not None
        assert default.name == "balanced-support"
        assert default.active_version_id is not None
        shadow = session.get(RoutingPolicyVersion, project.shadow_policy_version_id)
        assert shadow is not None
        assert shadow.version == 1
        shadow_policy = session.get(RoutingPolicy, shadow.policy_id)
        assert shadow_policy is not None
        assert shadow_policy.name == "cheapest"
        policies_ = session.scalars(select(RoutingPolicy)).all()
        assert all(p.active_version_id is not None for p in policies_)


def test_seed_records_the_synthetic_quality_evidence_by_deployment(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    with Session(engine) as session:
        evaluation_set = session.scalars(
            select(EvaluationSet).where(EvaluationSet.name == "support-classify-examples")
        ).one()
        assert evaluation_set.version == 3
        names = {d.id: d.name for d in session.scalars(select(Deployment))}
        results = {
            (names[r.deployment_id], r.evaluation_set_version): (r.pass_rate, r.source)
            for r in session.scalars(select(QualityGateResult))
        }
    assert results[("mock-fast", 3)][0] == Decimal("0.97")
    assert results[("local", 3)][0] == Decimal("0.91")
    assert ("mock-economy", 3) not in results  # only an older version's result exists: stale
    assert {source for _, source in results.values()} == {"seed"}


def test_reseeding_adds_nothing_and_keeps_operator_choices(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    with Session(engine) as session, session.begin():
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        # an operator pins a different policy as the default and clears the shadow
        policies.set_default_policy(session, project=project, policy_name="fastest", actor="op")
        policies.clear_shadow(session, project=project, actor="op")

    again = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)

    assert again.evaluation_results == 0
    assert count(engine, RoutingPolicyVersion) == 8  # no new versions
    with Session(engine) as session:
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        default = session.get(RoutingPolicy, project.default_policy_id)
        assert default is not None
        assert default.name == "fastest"
        assert project.shadow_policy_version_id is None


def test_a_changed_seed_document_is_published_but_not_activated(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService, tmp_path: Path
) -> None:
    seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    edited = tmp_path / "seed"
    shutil.copytree(SEED_DATA, edited)
    path = edited / "policies" / "balanced-support.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["constraints"]["deadline_ms"] = 20000
    path.write_text(json.dumps(document), encoding="utf-8")

    summary = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords, seed_dir=edited)

    assert summary.not_activated == ("balanced-support v2",)
    with Session(engine) as session:
        policy = session.scalar(
            select(RoutingPolicy).where(RoutingPolicy.name == "balanced-support")
        )
        assert policy is not None
        active = session.get(RoutingPolicyVersion, policy.active_version_id)
        assert active is not None
        assert active.version == 1  # an edit to the seed never silently changes routing


def test_a_policy_naming_a_missing_deployment_stops_the_seed(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService, tmp_path: Path
) -> None:
    broken = tmp_path / "seed"
    shutil.copytree(SEED_DATA, broken)
    catalog_path = broken / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["deployments"] = [d for d in catalog["deployments"] if d["name"] != "mock-premium"]
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    quality_path = broken / "quality.json"
    quality = json.loads(quality_path.read_text(encoding="utf-8"))
    quality["quality_results"] = [
        r for r in quality["quality_results"] if r["deployment"] != "mock-premium"
    ]
    quality_path.write_text(json.dumps(quality), encoding="utf-8")

    with pytest.raises(policies.PolicyValidationError, match="UNKNOWN_ALIAS"):
        seed_dev_data(engine, options(), sealer=sealer, passwords=passwords, seed_dir=broken)


def test_evidence_for_a_deployment_the_catalog_lacks_is_an_error_not_a_key_violation(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService, tmp_path: Path
) -> None:
    broken = tmp_path / "seed"
    shutil.copytree(SEED_DATA, broken)
    catalog_path = broken / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["deployments"] = [d for d in catalog["deployments"] if d["name"] != "mock-premium"]
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    with pytest.raises(ValueError, match=r"which catalog\.json does not define"):
        seed_dev_data(engine, options(), sealer=sealer, passwords=passwords, seed_dir=broken)


# --- the job itself -------------------------------------------------------------------


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "sqlite://",
        "app_env": "development",
        "dev_seed_api_key": DEV_KEY,
        "dev_encryption_key": "test-placeholder",
        "dev_admin_email": ADMIN_EMAIL,
        "dev_admin_password": ADMIN_PASSWORD,
        "dev_mock_provider_key": MOCK_KEY,
        "argon2_time_cost": 1,
        "argon2_memory_kib": 8,
        "argon2_parallelism": 1,
    }
    return Settings(**{**values, **overrides})  # type: ignore[arg-type]


def test_run_refuses_outside_development(engine: Engine) -> None:
    assert run(settings(app_env="production"), engine) == 1
    assert count(engine, Organization) == 0


def test_run_needs_a_key(engine: Engine) -> None:
    assert run(settings(dev_seed_api_key=None), engine) == 1


def test_run_needs_a_credential_key(engine: Engine, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(settings(dev_encryption_key=None), engine) == 1
    assert "no credential public keys" in capsys.readouterr().err


def test_run_seeds_and_prints_no_secret(engine: Engine, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(settings(), engine) == 0

    out = capsys.readouterr().out
    assert "seeded development data" in out
    assert ADMIN_EMAIL in out
    for secret in (DEV_KEY, ADMIN_PASSWORD, MOCK_KEY):
        assert secret not in out
    assert count(engine, VirtualApiKey) == 1


def test_seed_stores_the_synthetic_evaluation_set_sealed_and_never_overwrites_it(
    engine: Engine, sealer: CredentialSealer, passwords: PasswordService
) -> None:
    summary = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    assert summary.evaluation_sets == ("support-intents",)
    data = json.loads((SEED_DATA / "evaluations" / "support-intents.json").read_text("utf-8"))

    with Session(engine) as session:
        row = session.scalars(
            select(EvaluationSet).where(EvaluationSet.name == "support-intents")
        ).one()
        assert (row.version, row.item_count, row.synthetic) == (1, len(data["items"]), True)
        assert row.content_digest is not None
        items = session.scalars(
            select(EvaluationItem).where(EvaluationItem.evaluation_set_id == row.id)
        ).all()
        assert len(items) == len(data["items"])
        # sealed: the plaintext is not in the stored bytes, and only the opener reads it
        first = data["items"][0]["input"].encode()
        assert all(first not in item.sealed for item in items)
        opener = lab_opener_from_config(
            private_keys_json=None, dev_secret="test-only-placeholder", allow_dev_key=True
        )
        one = next(item for item in items if item.ordinal == 1)
        opened = json.loads(opener.open(one.sealed, context=item_context(row.org_id, row.id, 1, 1)))
        assert opened == {
            "input": data["items"][0]["input"],
            "expected": data["items"][0]["expected"],
        }

    with Session(engine) as session, session.begin():
        row = session.scalars(
            select(EvaluationSet).where(EvaluationSet.name == "support-intents")
        ).one()
        row.version = 7  # an operator uploaded new versions since

    again = seed_dev_data(engine, options(), sealer=sealer, passwords=passwords)
    assert again.evaluation_sets == ()
    with Session(engine) as session:
        row = session.scalars(
            select(EvaluationSet).where(EvaluationSet.name == "support-intents")
        ).one()
        assert row.version == 7
