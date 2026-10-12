"""Policy lifecycle (SPEC.md section 9.1): publish, activate, roll back, shadow.

Published versions are immutable and are only ever added. What changes over
time is a pointer: the policy's ``active_version_id``, the project's default
policy, and the project's shadow version. Rolling back is moving the pointer to
an earlier version, and every move is recorded as an audit event.

Every function works inside the caller's transaction and does not commit. There
is no HTTP surface for this yet: management endpoints need authentication and
roles, which arrive in Phase 3. Until then it is reached by ``app.policy_cli``
and the development seed.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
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

from app.models import (
    AuditEvent,
    EvaluationSet,
    Project,
    QualityGateResult,
    RoutingPolicy,
    RoutingPolicyVersion,
)


class PolicyError(Exception):
    """A lifecycle operation that cannot be done (unknown policy, nothing to roll back to...)."""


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
        raise PolicyError(f"no policy named {name!r} in this project")
    return policy


def _version(session: Session, policy: RoutingPolicy, number: int) -> RoutingPolicyVersion:
    version = session.scalar(
        select(RoutingPolicyVersion).where(
            RoutingPolicyVersion.policy_id == policy.id, RoutingPolicyVersion.version == number
        )
    )
    if version is None:
        raise PolicyError(f"policy {policy.name!r} has no version {number}")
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


def activate_version(
    session: Session, *, project: Project, policy_name: str, version: int, actor: str
) -> RoutingPolicyVersion:
    """Make ``version`` the one new requests use. Also how a rollback is done."""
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
    return target


def rollback(
    session: Session, *, project: Project, policy_name: str, actor: str
) -> RoutingPolicyVersion:
    """Re-activate the version before the active one."""
    policy = _policy(session, project, policy_name)
    if policy.active_version_id is None:
        raise PolicyError(f"policy {policy_name!r} has no active version to roll back from")
    current = session.get(RoutingPolicyVersion, policy.active_version_id)
    if current is None:
        raise PolicyError(f"policy {policy_name!r} has no active version to roll back from")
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
        raise PolicyError(f"policy {policy_name!r} has no version before {current.version}")
    return activate_version(
        session, project=project, policy_name=policy_name, version=earlier.version, actor=actor
    )


def set_default_policy(
    session: Session, *, project: Project, policy_name: str, actor: str
) -> RoutingPolicy:
    policy = _policy(session, project, policy_name)
    if policy.active_version_id is None:
        raise PolicyError(f"policy {policy_name!r} has no active version; activate one first")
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


# --- context for validation -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CatalogFacts:
    """What validation needs to know about deployments, from the catalog file."""

    aliases: frozenset[str]
    provider_by_alias: Mapping[str, str]
    region_by_alias: Mapping[str, str | None]
    capability_version_by_alias: Mapping[str, int]


def load_catalog(path: Path) -> dict[str, Any]:
    """Read the gateway's deployment catalog file as plain JSON."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PolicyError(f"cannot read the deployment catalog {path}: {exc.strerror}") from exc
    except json.JSONDecodeError as exc:
        raise PolicyError(f"the deployment catalog {path} is not valid JSON: {exc.msg}") from exc
    if not isinstance(raw, dict):
        raise PolicyError(f"the deployment catalog {path} must be a JSON object")
    return raw


def read_catalog_facts(raw: Mapping[str, Any]) -> CatalogFacts:
    """Pull the few facts policy validation needs out of the gateway's catalog JSON.

    Read as plain data on purpose: the catalog schema belongs to the gateway.
    """
    aliases: set[str] = set()
    providers: dict[str, str] = {}
    regions: dict[str, str | None] = {}
    versions: dict[str, int] = {}
    for entry in raw.get("deployments", []):
        alias = str(entry["alias"])
        aliases.add(alias)
        # ``provider`` is the vendor a policy's allowlist names. ``provider_type``
        # is the adapter kind (openai_compatible...) and is not a substitute.
        provider = entry.get("provider")
        if isinstance(provider, str):
            providers[alias] = provider
        region = entry.get("region")
        regions[alias] = region if isinstance(region, str) else None
        versions[alias] = int(entry.get("capability_version", 1))
    return CatalogFacts(frozenset(aliases), providers, regions, versions)


def build_context(
    session: Session, *, project: Project, document: Mapping[str, Any], facts: CatalogFacts | None
) -> PolicyContext:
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
        )
        versions = facts.capability_version_by_alias if facts is not None else {}
        passing[info.name] = frozenset(
            row.deployment_alias
            for row in rows
            if row.capability_version == versions.get(row.deployment_alias, row.capability_version)
            and row.pass_rate >= bar
            and row.sample_count >= min_samples
        )

    return PolicyContext(
        known_aliases=None if facts is None else facts.aliases,
        provider_by_alias=None if facts is None else facts.provider_by_alias,
        region_by_alias=None if facts is None else facts.region_by_alias,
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
