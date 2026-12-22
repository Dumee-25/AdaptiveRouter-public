"""Policy lifecycle (SPEC.md section 9.1): publish, activate, roll back, shadow.

Published versions are immutable and are only ever added. What changes over
time is a pointer: the policy's ``active_version_id``, the project's default
policy, and the project's shadow version. Rolling back is moving the pointer to
an earlier version, and every move is recorded as an audit event.

Every function works inside the caller's transaction and does not commit. It is
reached over HTTP by ``app.api.v1.policies`` (signed in, role-checked), by the
operator tool ``app.policy_cli``, and by the development seed.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from adaptive_router import (
    Issue,
    PolicyContext,
    ValidationReport,
    canonical_json,
    document_hash,
    parse_and_validate,
)
from adaptive_router.policies import PolicyDocument
from adaptive_router.types import EvaluationSetInfo
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connect import primary_deployments, project_catalog_facts
from app.models import (
    AuditEvent,
    EvaluationSet,
    LiveShadowConfig,
    PolicyCanary,
    Project,
    QualityGateResult,
    RoutingPolicy,
    RoutingPolicyVersion,
)

# Why a canary ended when somebody moved the policy's pointer underneath it.
CANARY_POLICY_MOVED = "POLICY_MOVED"
# The audit event of a live shadow approval that is over.
LIVE_SHADOW_ENDED = "live_shadow.ended"


class PolicyError(Exception):
    """A lifecycle operation that cannot be done (unknown policy, nothing to roll back to...)."""


class PolicyNotFound(PolicyError):
    """No policy of that name in the project."""


class PolicyVersionNotFound(PolicyError):
    """The policy has no such version."""


class PolicyStateError(PolicyError):
    """The operation is not possible in the policy's current state (nothing active, ...)."""


class PolicyValidationError(PolicyError):
    def __init__(self, report: ValidationReport) -> None:
        issues = "; ".join(f"{i.path}: {i.code}" for i in report.errors)
        super().__init__(f"policy is not valid: {issues}")
        self.report = report


@dataclass(frozen=True, slots=True)
class PublishedVersion:
    policy_id: UUID
    version_id: UUID
    name: str
    version: int
    document_hash: str
    # False when the document was identical to the latest version, so nothing was added.
    created: bool
    # Non-fatal findings from validation, e.g. a quality gate nothing passes yet.
    warnings: tuple[Issue, ...] = ()


def _audit(
    session: Session,
    *,
    project: Project,
    actor: str,
    event: str,
    subject: str,
    metadata: Mapping[str, Any],
) -> None:
    session.add(
        AuditEvent(
            org_id=project.org_id,
            project_id=project.id,
            actor=actor,
            event=event,
            subject=subject,
            event_metadata=dict(metadata),
        )
    )


def _policy(session: Session, project: Project, name: str) -> RoutingPolicy:
    policy = session.scalar(
        select(RoutingPolicy).where(
            RoutingPolicy.project_id == project.id, RoutingPolicy.name == name
        )
    )
    if policy is None:
        raise PolicyNotFound(f"no policy named {name!r} in this project")
    return policy


def _version(session: Session, policy: RoutingPolicy, number: int) -> RoutingPolicyVersion:
    version = session.scalar(
        select(RoutingPolicyVersion).where(
            RoutingPolicyVersion.policy_id == policy.id, RoutingPolicyVersion.version == number
        )
    )
    if version is None:
        raise PolicyVersionNotFound(f"policy {policy.name!r} has no version {number}")
    return version


def publish_policy(
    session: Session,
    *,
    project: Project,
    document: Mapping[str, Any],
    published_by: str,
    context: PolicyContext | None = None,
) -> PublishedVersion:
    """Validate a policy document and add it as the next immutable version.

    Re-publishing a document identical to the latest version is a no-op, so
    seeds and scripts can be re-run safely.
    """
    if context is None:
        context = build_context(session, project=project, document=document)
    parsed, report = parse_and_validate(document, context)
    if parsed is None or not report.ok:
        raise PolicyValidationError(report)

    policy = session.scalar(
        select(RoutingPolicy).where(
            RoutingPolicy.project_id == project.id, RoutingPolicy.name == parsed.name
        )
    )
    if policy is None:
        policy = RoutingPolicy(org_id=project.org_id, project_id=project.id, name=parsed.name)
        session.add(policy)
        session.flush()

    digest = document_hash(parsed)
    latest = session.scalar(
        select(RoutingPolicyVersion)
        .where(RoutingPolicyVersion.policy_id == policy.id)
        .order_by(RoutingPolicyVersion.version.desc())
        .limit(1)
    )
    if latest is not None and latest.document_hash == digest:
        return PublishedVersion(
            policy.id, latest.id, policy.name, latest.version, digest, False, report.warnings
        )

    number = 1 if latest is None else latest.version + 1
    row = RoutingPolicyVersion(
        org_id=project.org_id,
        project_id=project.id,
        policy_id=policy.id,
        version=number,
        document=json.loads(canonical_json(parsed)),
        document_hash=digest,
        published_by=published_by,
    )
    session.add(row)
    session.flush()
    _audit(
        session,
        project=project,
        actor=published_by,
        event="policy.published",
        subject=policy.name,
        metadata={"version": number, "document_hash": digest, "version_id": str(row.id)},
    )
    return PublishedVersion(policy.id, row.id, policy.name, number, digest, True, report.warnings)


def end_canary_of_moved_policy(
    session: Session, *, policy: RoutingPolicy, actor: str, now: datetime
) -> None:
    """End the policy's running canary once its baseline is no longer the active version.

    A canary compares a candidate with what is in force. When that changes there is
    nothing left to compare with, and the gateway already ignores the canary.
    """
    canary = session.scalar(
        select(PolicyCanary)
        .where(PolicyCanary.policy_id == policy.id, PolicyCanary.status == "running")
        .with_for_update()
    )
    if canary is None or canary.baseline_version_id == policy.active_version_id:
        return
    canary.status = "stopped"
    canary.end_reason = CANARY_POLICY_MOVED
    canary.ended_by = actor
    canary.ended_at = now
    session.add(
        AuditEvent(
            org_id=policy.org_id,
            project_id=policy.project_id,
            actor=actor,
            event="canary.stopped",
            subject=policy.name,
            event_metadata={"canary_id": str(canary.id), "reason": CANARY_POLICY_MOVED},
        )
    )
    session.flush()


def activate_version(
    session: Session, *, project: Project, policy_name: str, version: int, actor: str
) -> RoutingPolicyVersion:
    """Make ``version`` the one new requests use. Also how a rollback is done.

    Ends the policy's running canary, if this moves the version it is compared with.
    """
    policy = _policy(session, project, policy_name)
    target = _version(session, policy, version)

    previous: int | None = None
    if policy.active_version_id is not None:
        current = session.get(RoutingPolicyVersion, policy.active_version_id)
        previous = None if current is None else current.version
    policy.active_version_id = target.id
    session.flush()
    _audit(
        session,
        project=project,
        actor=actor,
        event="policy.activated",
        subject=policy.name,
        metadata={"version": version, "previous_version": previous, "version_id": str(target.id)},
    )
    end_canary_of_moved_policy(session, policy=policy, actor=actor, now=datetime.now(UTC))
    return target


def rollback(
    session: Session, *, project: Project, policy_name: str, actor: str
) -> RoutingPolicyVersion:
    """Re-activate the version before the active one."""
    policy = _policy(session, project, policy_name)
    if policy.active_version_id is None:
        raise PolicyStateError(f"policy {policy_name!r} has no active version to roll back from")
    current = session.get(RoutingPolicyVersion, policy.active_version_id)
    if current is None:
        raise PolicyStateError(f"policy {policy_name!r} has no active version to roll back from")
    earlier = session.scalar(
        select(RoutingPolicyVersion)
        .where(
            RoutingPolicyVersion.policy_id == policy.id,
            RoutingPolicyVersion.version < current.version,
        )
        .order_by(RoutingPolicyVersion.version.desc())
        .limit(1)
    )
    if earlier is None:
        raise PolicyStateError(f"policy {policy_name!r} has no version before {current.version}")
    return activate_version(
        session, project=project, policy_name=policy_name, version=earlier.version, actor=actor
    )


def set_default_policy(
    session: Session, *, project: Project, policy_name: str, actor: str
) -> RoutingPolicy:
    policy = _policy(session, project, policy_name)
    if policy.active_version_id is None:
        raise PolicyStateError(f"policy {policy_name!r} has no active version; activate one first")
    project.default_policy_id = policy.id
    session.flush()
    _audit(
        session,
        project=project,
        actor=actor,
        event="policy.default_set",
        subject=policy.name,
        metadata={"policy_id": str(policy.id)},
    )
    return policy


def find_live_shadow(session: Session, project: Project) -> LiveShadowConfig | None:
    """The project's live shadow approval, expired or not (ADR 0047)."""
    return session.scalar(select(LiveShadowConfig).where(LiveShadowConfig.project_id == project.id))


def _end_live_shadow_of_moved_policy(session: Session, *, project: Project, actor: str) -> None:
    """An approval is for one shadow version: moving the pointer ends it, so moving it
    back does not quietly start billed calls again."""
    config = find_live_shadow(session, project)
    if config is None or config.policy_version_id == project.shadow_policy_version_id:
        return
    _audit(
        session,
        project=project,
        actor=actor,
        event=LIVE_SHADOW_ENDED,
        subject=f"project:{project.id}",
        metadata={"config_id": str(config.id), "reason": "SHADOW_POLICY_MOVED"},
    )
    session.delete(config)
    session.flush()


def set_shadow_version(
    session: Session, *, project: Project, policy_name: str, version: int, actor: str
) -> RoutingPolicyVersion:
    """Designate a version for observe mode. It never changes what is served."""
    policy = _policy(session, project, policy_name)
    target = _version(session, policy, version)
    project.shadow_policy_version_id = target.id
    session.flush()
    _audit(
        session,
        project=project,
        actor=actor,
        event="policy.shadow_set",
        subject=policy.name,
        metadata={"version": version, "version_id": str(target.id)},
    )
    _end_live_shadow_of_moved_policy(session, project=project, actor=actor)
    return target


def clear_shadow(session: Session, *, project: Project, actor: str) -> None:
    project.shadow_policy_version_id = None
    session.flush()
    _audit(
        session,
        project=project,
        actor=actor,
        event="policy.shadow_cleared",
        subject="",
        metadata={},
    )
    _end_live_shadow_of_moved_policy(session, project=project, actor=actor)


# --- context for validation -----------------------------------------------------------


def build_context(
    session: Session, *, project: Project, document: Mapping[str, Any]
) -> PolicyContext:
    """What a document is validated against: the project's catalog and its evidence.

    Everything comes from the database, so a policy can only name aliases that
    exist for this project, with vendors and regions that really are theirs.
    """
    facts = project_catalog_facts(session, project.id)
    primaries = primary_deployments(session, project.id)
    sets = {
        row.name: EvaluationSetInfo(row.name, row.version, row.task_class, row.scoring_method)
        for row in session.scalars(
            select(EvaluationSet).where(EvaluationSet.project_id == project.id)
        )
    }

    passing: dict[str, frozenset[str]] = {}
    gates = (
        document.get("constraints", {}).get("quality_gates", [])
        if isinstance(document, Mapping)
        else []
    )
    for gate in gates if isinstance(gates, list) else []:
        info = sets.get(str(gate.get("evaluation_set", "")))
        if info is None:
            continue
        try:
            bar = Decimal(str(gate.get("min_pass_rate")))
            min_samples = int(gate.get("min_samples", 1))
        except (ArithmeticError, ValueError, TypeError):
            continue
        rows = session.scalars(
            select(QualityGateResult)
            .join(EvaluationSet, EvaluationSet.id == QualityGateResult.evaluation_set_id)
            .where(
                EvaluationSet.project_id == project.id,
                EvaluationSet.name == info.name,
                QualityGateResult.evaluation_set_version == info.version,
            )
        ).all()
        passing[info.name] = frozenset(
            alias
            for alias, (deployment, _account) in primaries.items()
            if any(
                row.deployment_id == deployment.id
                # valid only for the deployment version it ran on (SPEC.md 7.8)
                and row.capability_version == deployment.capability_version
                and row.pass_rate >= bar
                and row.sample_count >= min_samples
                for row in rows
            )
        )

    return PolicyContext(
        known_aliases=facts.aliases,
        provider_by_alias=facts.provider_by_alias,
        region_by_alias=facts.region_by_alias,
        task_classes=frozenset(project.task_classes),
        evaluation_sets=sets,
        passing_aliases=passing,
    )


def parsed_document(version: RoutingPolicyVersion) -> PolicyDocument:
    """The stored document as a typed policy (it was validated when published)."""
    parsed, report = parse_and_validate(version.document)
    if parsed is None:
        raise PolicyError(f"stored policy version {version.id} is not a valid document: {report}")
    return parsed
