import copy
import json
from collections.abc import Iterator
from typing import Any

import pytest
from adaptive_router import document_hash, parse_policy
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app import policies
from app.models import (
    AuditEvent,
    EvaluationSet,
    Project,
    RoutingPolicy,
    RoutingPolicyVersion,
)
from app.seed import SEED_DATA
from tests.factories import (
    add_evaluation_set,
    add_organization,
    add_project,
    add_result,
    standard_catalog,
)

BALANCED: dict[str, Any] = json.loads(
    (SEED_DATA / "policies" / "balanced-support.json").read_text(encoding="utf-8")
)


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """A project with the four-deployment catalog and the evaluation set the policy gates on."""
    with Session(engine) as db:
        org = add_organization(db, "org")
        project = add_project(db, org, task_classes=("general", "classify"))
        standard_catalog(db, org, project)
        add_evaluation_set(db, project)
        yield db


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


def test_publishing_checks_aliases_against_the_projects_catalog(
    session: Session, project: Project
) -> None:
    broken = copy.deepcopy(BALANCED)
    broken["routing"]["allowed_model_aliases"].append("not-in-catalog")

    with pytest.raises(policies.PolicyValidationError) as info:
        publish(session, project, broken)

    assert "UNKNOWN_ALIAS" in {i.code for i in info.value.report.errors}


def test_a_provider_allowlist_must_match_a_vendor_in_the_pool(
    session: Session, project: Project
) -> None:
    elsewhere = copy.deepcopy(BALANCED)
    elsewhere["constraints"]["provider_allowlist"] = ["some-other-vendor"]

    with pytest.raises(policies.PolicyValidationError) as info:
        publish(session, project, elsewhere)

    assert "NO_ELIGIBLE_PROVIDER" in {i.code for i in info.value.report.errors}


def test_a_gate_must_name_an_evaluation_set_of_this_project(
    session: Session, project: Project
) -> None:
    for evaluation_set in session.scalars(select(EvaluationSet)).all():
        session.delete(evaluation_set)
    session.flush()

    with pytest.raises(policies.PolicyValidationError) as info:
        publish(session, project, BALANCED)

    assert "UNKNOWN_EVALUATION_SET" in {i.code for i in info.value.report.errors}


def test_a_gate_that_nothing_passes_is_a_warning_not_an_error(
    session: Session, project: Project
) -> None:
    result = publish(session, project, BALANCED)

    assert result.created
    assert [w.code for w in result.warnings] == ["NO_ALIAS_PASSES_GATE"]


def test_a_gate_some_deployment_passes_has_no_warning(session: Session, project: Project) -> None:
    evaluation_set = session.scalars(select(EvaluationSet)).one()
    deployment = _deployment(session, "mock-fast")
    add_result(session, project, evaluation_set, deployment, "0.97")

    assert publish(session, project, BALANCED).warnings == ()


def test_results_for_another_capability_version_do_not_count(
    session: Session, project: Project
) -> None:
    evaluation_set = session.scalars(select(EvaluationSet)).one()
    deployment = _deployment(session, "mock-fast")
    add_result(session, project, evaluation_set, deployment, "0.99", capability_version=7)

    result = publish(session, project, BALANCED)

    assert [w.code for w in result.warnings] == ["NO_ALIAS_PASSES_GATE"]


def test_results_for_an_older_evaluation_set_version_do_not_count(
    session: Session, project: Project
) -> None:
    evaluation_set = session.scalars(select(EvaluationSet)).one()
    deployment = _deployment(session, "mock-fast")
    add_result(session, project, evaluation_set, deployment, "0.99", set_version=2)

    result = publish(session, project, BALANCED)

    assert [w.code for w in result.warnings] == ["NO_ALIAS_PASSES_GATE"]


def test_a_result_below_the_bar_or_with_too_few_samples_does_not_pass(
    session: Session, project: Project
) -> None:
    evaluation_set = session.scalars(select(EvaluationSet)).one()
    add_result(session, project, evaluation_set, _deployment(session, "mock-fast"), "0.80")
    add_result(
        session, project, evaluation_set, _deployment(session, "mock-premium"), "0.99", samples=10
    )

    result = publish(session, project, BALANCED)

    assert [w.code for w in result.warnings] == ["NO_ALIAS_PASSES_GATE"]


def _deployment(session: Session, name: str) -> Any:
    from app.models import Deployment

    return session.scalars(select(Deployment).where(Deployment.name == name)).one()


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
