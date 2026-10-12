import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session
from tenax_security.virtual_keys import hash_key

from app import policies
from app.models import (
    EvaluationSet,
    Organization,
    Project,
    QualityGateResult,
    RoutingPolicy,
    RoutingPolicyVersion,
    VirtualApiKey,
)
from app.schema_state import alembic_config
from app.seed import (
    DEV_ORG_ID,
    DEV_PROJECT_ID,
    DEV_TASK_CLASSES,
    SEED_DATA,
    run,
    seed_dev_data,
)
from app.settings import Settings

DEV_KEY = "tx_test_dev_only_key_for_local_use_0000000000000000000"


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    url = f"sqlite:///{(tmp_path / 'seed.sqlite').as_posix()}"
    config = alembic_config()
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    return create_engine(url)


def _count(engine: Engine, model: type) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def test_seed_creates_the_org_project_and_key(engine: Engine) -> None:
    summary = seed_dev_data(engine, DEV_KEY)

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
        assert key.expires_at is None


def test_the_plaintext_key_is_never_stored(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY)

    with Session(engine) as session:
        key = session.scalar(select(VirtualApiKey))
        assert key is not None
        stored = " ".join(
            str(value) for value in (key.name, key.key_prefix, key.key_hash, key.scopes)
        )
    assert DEV_KEY not in stored
    assert key.key_prefix == DEV_KEY[:12]


def test_seed_is_idempotent(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY)
    second = seed_dev_data(engine, DEV_KEY)

    assert second.created_key is False
    assert _count(engine, Organization) == 1
    assert _count(engine, Project) == 1
    assert _count(engine, VirtualApiKey) == 1


def test_a_different_key_is_added_not_swapped(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY)
    seed_dev_data(engine, "tx_test_another_dev_only_key_0000000000000000000")

    assert _count(engine, VirtualApiKey) == 2
    assert _count(engine, Project) == 1


def test_an_invalid_key_is_refused(engine: Engine) -> None:
    with pytest.raises(ValueError, match="not a valid virtual key"):
        seed_dev_data(engine, "not-a-key")

    assert _count(engine, Organization) == 0


def test_run_refuses_outside_development(engine: Engine) -> None:
    settings = Settings(database_url="sqlite://", app_env="production", dev_seed_api_key=DEV_KEY)

    assert run(settings, engine) == 1
    assert _count(engine, Organization) == 0


def test_run_needs_a_key(engine: Engine) -> None:
    settings = Settings(database_url="sqlite://", app_env="development")

    assert run(settings, engine) == 1


def test_run_seeds_and_does_not_print_the_key(
    engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(database_url="sqlite://", app_env="development", dev_seed_api_key=DEV_KEY)

    assert run(settings, engine) == 0

    out = capsys.readouterr().out
    assert "seeded development data" in out
    assert DEV_KEY not in out
    assert _count(engine, VirtualApiKey) == 1


# --- policies, evaluation evidence and the pointers ------------------------------------------

CATALOG = {
    "deployments": [
        {"alias": "mock-economy", "provider": "mock", "region": "eu-west"},
        {"alias": "mock-fast", "provider": "mock", "region": "eu-west"},
        {"alias": "mock-premium", "provider": "mock", "region": "us-east"},
        {"alias": "local", "provider": "ollama", "region": "local"},
    ]
}


def test_seed_publishes_activates_and_points_the_project_at_its_policies(engine: Engine) -> None:
    summary = seed_dev_data(engine, DEV_KEY, catalog=CATALOG)

    assert set(summary.policies) == {"balanced-support", "cheapest", "fastest", "escalation"}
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
        # every policy is active, so each can be named in x-tenax-policy
        policies_ = session.scalars(select(RoutingPolicy)).all()
        assert all(p.active_version_id is not None for p in policies_)


def test_seed_records_the_synthetic_quality_evidence(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY, catalog=CATALOG)

    with Session(engine) as session:
        evaluation_set = session.scalar(select(EvaluationSet))
        assert evaluation_set is not None
        assert (evaluation_set.name, evaluation_set.version) == ("support-classify-examples", 3)
        results = {
            (r.deployment_alias, r.evaluation_set_version): (r.pass_rate, r.source)
            for r in session.scalars(select(QualityGateResult))
        }
    assert results[("mock-fast", 3)][0] == Decimal("0.97")
    assert results[("local", 3)][0] == Decimal("0.91")
    assert ("mock-economy", 3) not in results  # only an older version's result exists: stale
    assert {source for _, source in results.values()} == {"seed"}


def test_reseeding_adds_nothing_and_keeps_operator_choices(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY, catalog=CATALOG)
    with Session(engine) as session, session.begin():
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        # an operator pins a different policy as the default and clears the shadow
        policies.set_default_policy(session, project=project, policy_name="fastest", actor="op")
        policies.clear_shadow(session, project=project, actor="op")

    again = seed_dev_data(engine, DEV_KEY, catalog=CATALOG)

    assert again.evaluation_results == 0
    with Session(engine) as session:
        assert _count(engine, RoutingPolicyVersion) == 4  # no new versions
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        default = session.get(RoutingPolicy, project.default_policy_id)
        assert default is not None
        assert default.name == "fastest"
        assert project.shadow_policy_version_id is None


def test_seed_policies_are_checked_against_the_catalog(engine: Engine) -> None:
    thin = {"deployments": [{"alias": "mock-fast", "provider": "mock", "region": "eu-west"}]}

    with pytest.raises(policies.PolicyValidationError, match="UNKNOWN_ALIAS"):
        seed_dev_data(engine, DEV_KEY, catalog=thin)


def test_a_changed_seed_document_is_published_but_not_activated(
    engine: Engine, tmp_path: Path
) -> None:
    seed_dev_data(engine, DEV_KEY, catalog=CATALOG)
    edited = tmp_path / "seed"
    shutil.copytree(SEED_DATA, edited)
    path = edited / "policies" / "balanced-support.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["constraints"]["deadline_ms"] = 20000
    path.write_text(json.dumps(document), encoding="utf-8")

    summary = seed_dev_data(engine, DEV_KEY, catalog=CATALOG, seed_dir=edited)

    assert summary.not_activated == ("balanced-support v2",)
    with Session(engine) as session:
        policy = session.scalar(
            select(RoutingPolicy).where(RoutingPolicy.name == "balanced-support")
        )
        assert policy is not None
        active = session.get(RoutingPolicyVersion, policy.active_version_id)
        assert active is not None
        assert active.version == 1  # an edit to the seed never silently changes routing


def test_the_seed_policies_agree_with_the_gateways_development_catalog(engine: Engine) -> None:
    # Both files live in this repository and drift between them is otherwise only
    # found when the Compose stack's seed job fails.
    path = Path(__file__).resolve().parents[2] / "gateway" / "config" / "deployments.dev.json"

    catalog = policies.load_catalog(path)
    summary = seed_dev_data(engine, DEV_KEY, catalog=catalog)

    assert set(summary.policies) == {"balanced-support", "cheapest", "fastest", "escalation"}
    assert summary.not_activated == ()
