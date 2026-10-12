import copy
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from adaptive_router import document_hash, parse_policy
from alembic import command
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session

from app import policies
from app.models import (
    AuditEvent,
    Organization,
    Project,
    RoutingPolicy,
    RoutingPolicyVersion,
)
from app.schema_state import alembic_config
from app.seed import SEED_DATA

BALANCED: dict[str, Any] = json.loads(
    (SEED_DATA / "policies" / "balanced-support.json").read_text(encoding="utf-8")
)

CATALOG: dict[str, Any] = {
    "deployments": [
        {"alias": "mock-economy", "provider": "mock", "region": "eu-west"},
        {"alias": "mock-fast", "provider": "mock", "region": "eu-west"},
        {"alias": "mock-premium", "provider": "mock", "region": "us-east"},
        {"alias": "local", "provider": "ollama", "region": "local", "capability_version": 1},
    ]
}


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    url = f"sqlite:///{(tmp_path / 'policies.sqlite').as_posix()}"
    config = alembic_config()
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    return create_engine(url)


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        org = Organization(name="org", status="active")
        session.add(org)
        session.flush()
        session.add(
            Project(
                org_id=org.id,
                environment="development",
                name="dev",
                task_classes=["general", "classify"],
            )
        )
        session.flush()
        yield session


@pytest.fixture
def project(session: Session) -> Project:
    return session.scalars(select(Project)).one()


def doc(**changes: Any) -> dict[str, Any]:
    out = copy.deepcopy(BALANCED)
    for key, value in changes.items():
        out[key] = value
    return out


def publish(
    session: Session, project: Project, document: dict[str, Any]
) -> policies.PublishedVersion:
    return policies.publish_policy(
        session, project=project, document=document, published_by="tester"
    )


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


# --- publishing ---------------------------------------------------------------------


def test_publish_stores_an_immutable_version_with_its_hash(
    session: Session, project: Project
) -> None:
    result = publish(session, project, BALANCED)

    assert (result.name, result.version, result.created) == ("balanced-support", 1, True)
    row = session.get(RoutingPolicyVersion, result.version_id)
    assert row is not None
    parsed, _ = parse_policy(row.document)
    assert parsed is not None
    assert row.document_hash == document_hash(parsed) == result.document_hash
    assert row.published_by == "tester"
    assert row.project_id == project.id


def test_publishing_does_not_activate(session: Session, project: Project) -> None:
    result = publish(session, project, BALANCED)

    policy = session.get(RoutingPolicy, result.policy_id)
    assert policy is not None
    assert policy.active_version_id is None
    assert project.default_policy_id is None


def test_republishing_an_identical_document_is_a_no_op(session: Session, project: Project) -> None:
    first = publish(session, project, BALANCED)
    second = publish(session, project, copy.deepcopy(BALANCED))

    assert second.created is False
    assert second.version_id == first.version_id
    assert count(session, RoutingPolicyVersion) == 1


def test_a_changed_document_becomes_the_next_version(session: Session, project: Project) -> None:
    publish(session, project, BALANCED)
    changed = copy.deepcopy(BALANCED)
    changed["constraints"]["deadline_ms"] = 20000

    second = publish(session, project, changed)

    assert (second.version, second.created) == (2, True)
    assert count(session, RoutingPolicy) == 1
    versions = session.scalars(
        select(RoutingPolicyVersion).order_by(RoutingPolicyVersion.version)
    ).all()
    assert [v.document["constraints"]["deadline_ms"] for v in versions] == [25000, 20000]


def test_an_invalid_policy_is_refused_and_nothing_is_written(
    session: Session, project: Project
) -> None:
    bad = copy.deepcopy(BALANCED)
    bad["routing"]["objective_weights"]["cost"] = 0.9

    with pytest.raises(policies.PolicyValidationError) as info:
        publish(session, project, bad)

    assert "WEIGHTS_DO_NOT_SUM_TO_ONE" in {i.code for i in info.value.report.errors}
    assert count(session, RoutingPolicy) == 0
    assert count(session, RoutingPolicyVersion) == 0


def test_a_structurally_broken_document_is_refused(session: Session, project: Project) -> None:
    with pytest.raises(policies.PolicyValidationError):
        publish(session, project, {"schema_version": 1, "name": "x"})


def test_publishing_checks_aliases_against_the_catalog(session: Session, project: Project) -> None:
    facts = policies.read_catalog_facts(CATALOG)
    broken = copy.deepcopy(BALANCED)
    broken["routing"]["allowed_model_aliases"].append("not-in-catalog")
    context = policies.build_context(session, project=project, document=broken, facts=facts)

    with pytest.raises(policies.PolicyValidationError) as info:
        policies.publish_policy(
            session, project=project, document=broken, published_by="t", context=context
        )

    assert "UNKNOWN_ALIAS" in {i.code for i in info.value.report.errors}


def test_a_gate_must_name_an_evaluation_set_of_this_project(
    session: Session, project: Project
) -> None:
    facts = policies.read_catalog_facts(CATALOG)
    context = policies.build_context(session, project=project, document=BALANCED, facts=facts)

    with pytest.raises(policies.PolicyValidationError) as info:
        policies.publish_policy(
            session, project=project, document=BALANCED, published_by="t", context=context
        )

    assert "UNKNOWN_EVALUATION_SET" in {i.code for i in info.value.report.errors}


def test_a_gate_that_nothing_passes_is_a_warning_not_an_error(
    session: Session, project: Project
) -> None:
    from app.models import EvaluationSet

    session.add(
        EvaluationSet(
            org_id=project.org_id,
            project_id=project.id,
            name="support-classify-examples",
            task_class="classify",
            version=3,
            scoring_method="exact_match",
            item_count=10,
        )
    )
    session.flush()
    facts = policies.read_catalog_facts(CATALOG)
    context = policies.build_context(session, project=project, document=BALANCED, facts=facts)

    result = policies.publish_policy(
        session, project=project, document=BALANCED, published_by="t", context=context
    )

    assert result.created
    assert context.passing_aliases["support-classify-examples"] == frozenset()


# --- activation, rollback, pointers ---------------------------------------------------------


def two_versions(session: Session, project: Project) -> None:
    publish(session, project, BALANCED)
    changed = copy.deepcopy(BALANCED)
    changed["constraints"]["deadline_ms"] = 20000
    publish(session, project, changed)


def active_number(session: Session, project: Project) -> int | None:
    policy = session.scalar(select(RoutingPolicy).where(RoutingPolicy.project_id == project.id))
    assert policy is not None
    if policy.active_version_id is None:
        return None
    version = session.get(RoutingPolicyVersion, policy.active_version_id)
    return None if version is None else version.version


def test_activate_moves_the_pointer_and_audits_it(session: Session, project: Project) -> None:
    two_versions(session, project)

    policies.activate_version(
        session, project=project, policy_name="balanced-support", version=1, actor="alice"
    )
    policies.activate_version(
        session, project=project, policy_name="balanced-support", version=2, actor="alice"
    )

    assert active_number(session, project) == 2
    events = session.scalars(
        select(AuditEvent).where(AuditEvent.event == "policy.activated").order_by(AuditEvent.id)
    ).all()
    metadata = sorted(
        ((e.event_metadata["version"], e.event_metadata["previous_version"]) for e in events),
        key=lambda pair: pair[0],
    )
    assert metadata == [(1, None), (2, 1)]
    assert {e.actor for e in events} == {"alice"}


def test_rollback_reactivates_the_previous_immutable_version(
    session: Session, project: Project
) -> None:
    two_versions(session, project)
    policies.activate_version(
        session, project=project, policy_name="balanced-support", version=2, actor="a"
    )
    versions_before = {
        v.version: v.document_hash for v in session.scalars(select(RoutingPolicyVersion))
    }

    rolled = policies.rollback(session, project=project, policy_name="balanced-support", actor="a")

    assert rolled.version == 1
    assert active_number(session, project) == 1
    versions_after = {
        v.version: v.document_hash for v in session.scalars(select(RoutingPolicyVersion))
    }
    assert versions_after == versions_before  # nothing was rewritten


def test_rollback_with_nothing_earlier_is_an_error(session: Session, project: Project) -> None:
    publish(session, project, BALANCED)
    policies.activate_version(
        session, project=project, policy_name="balanced-support", version=1, actor="a"
    )

    with pytest.raises(policies.PolicyError, match="no version before"):
        policies.rollback(session, project=project, policy_name="balanced-support", actor="a")


def test_activating_an_unknown_version_or_policy_is_an_error(
    session: Session, project: Project
) -> None:
    publish(session, project, BALANCED)

    with pytest.raises(policies.PolicyError, match="no version 9"):
        policies.activate_version(
            session, project=project, policy_name="balanced-support", version=9, actor="a"
        )
    with pytest.raises(policies.PolicyError, match="no policy named"):
        policies.activate_version(
            session, project=project, policy_name="ghost", version=1, actor="a"
        )


def test_the_default_policy_needs_an_active_version(session: Session, project: Project) -> None:
    publish(session, project, BALANCED)

    with pytest.raises(policies.PolicyError, match="no active version"):
        policies.set_default_policy(
            session, project=project, policy_name="balanced-support", actor="a"
        )

    policies.activate_version(
        session, project=project, policy_name="balanced-support", version=1, actor="a"
    )
    chosen = policies.set_default_policy(
        session, project=project, policy_name="balanced-support", actor="a"
    )
    assert project.default_policy_id == chosen.id


def test_shadow_can_be_set_and_cleared_without_touching_the_served_policy(
    session: Session, project: Project
) -> None:
    two_versions(session, project)
    policies.activate_version(
        session, project=project, policy_name="balanced-support", version=1, actor="a"
    )

    shadow = policies.set_shadow_version(
        session, project=project, policy_name="balanced-support", version=2, actor="a"
    )
    assert project.shadow_policy_version_id == shadow.id
    assert active_number(session, project) == 1  # serving is unchanged

    policies.clear_shadow(session, project=project, actor="a")
    assert project.shadow_policy_version_id is None
    events = {e.event for e in session.scalars(select(AuditEvent))}
    assert {"policy.shadow_set", "policy.shadow_cleared"} <= events


def test_policies_are_scoped_to_their_project(session: Session, project: Project) -> None:
    publish(session, project, BALANCED)
    other = Project(
        org_id=project.org_id, environment="development", name="other", task_classes=["general"]
    )
    session.add(other)
    session.flush()

    with pytest.raises(policies.PolicyError, match="no policy named"):
        policies.activate_version(
            session, project=other, policy_name="balanced-support", version=1, actor="a"
        )


# --- reading the gateway's catalog --------------------------------------------------------


def test_catalog_facts_use_the_vendor_not_the_adapter_kind() -> None:
    facts = policies.read_catalog_facts(
        {
            "deployments": [
                {"alias": "a", "provider": "ollama", "provider_type": "openai_compatible"},
                {"alias": "b", "provider_type": "openai_compatible"},
            ]
        }
    )

    assert facts.aliases == frozenset({"a", "b"})
    assert dict(facts.provider_by_alias) == {"a": "ollama"}  # b declares no vendor
    assert dict(facts.region_by_alias) == {"a": None, "b": None}


def test_a_catalog_file_is_read_as_plain_json(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps(CATALOG), encoding="utf-8")
    assert policies.load_catalog(good) == CATALOG

    for name, content, message in (
        ("missing.json", None, "cannot read"),
        ("broken.json", "{nope", "not valid JSON"),
        ("list.json", "[]", "must be a JSON object"),
    ):
        path = tmp_path / name
        if content is not None:
            path.write_text(content, encoding="utf-8")
        with pytest.raises(policies.PolicyError, match=message):
            policies.load_catalog(path)
