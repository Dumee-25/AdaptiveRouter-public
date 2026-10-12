"""Development seed: a synthetic organization, project, key, policies and quality evidence.

``python -m app.seed`` (the Compose ``seed`` job) makes the local stack usable
without a management UI, which arrives in Phase 3. It refuses to run unless
``APP_ENV=development``, is idempotent, and never prints the key.

Re-running it never overrides an operator's choices: a policy that already has
an active version keeps it, and a default or shadow pointer that has ever been
set or cleared stays as the operator left it (the audit log is how a cleared
pointer is told apart from one that was never set).

The quality results are **synthetic fixtures**, not measurements of any model;
they exist so the quality gate has evidence to act on until Tenax Lab produces
real results (SPEC.md section 19, Phase 6).
"""

import json
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from tenax_security.virtual_keys import hash_key, is_valid_key_format, key_prefix

from app import policies
from app.db import create_db_engine
from app.models import (
    AuditEvent,
    EvaluationSet,
    Organization,
    Project,
    QualityGateResult,
    RoutingPolicy,
    RoutingPolicyVersion,
    VirtualApiKey,
)
from app.settings import Settings

# Stable IDs, so re-running the seed (and the gateway's tests) can rely on them.
_NAMESPACE = uuid.UUID("7d1b1c0e-5d6f-4f55-9a50-1d2f6f0c0a01")
DEV_ORG_ID = uuid.uuid5(_NAMESPACE, "organization/dev")
DEV_PROJECT_ID = uuid.uuid5(_NAMESPACE, "project/dev")

# SPEC.md section 3.1: summarize, classify, extract, code, general.
DEV_TASK_CLASSES = ["general", "summarize", "classify", "extract", "code"]
DEV_KEY_SCOPES = ["inference"]

SEED_DATA = Path(__file__).resolve().parents[1] / "seed_data"
SEED_ACTOR = "seed"
DEFAULT_POLICY = "balanced-support"
SHADOW_POLICY = "cheapest"
EVALUATED_AT = datetime(2026, 10, 1, tzinfo=UTC)


@dataclass(frozen=True)
class SeedSummary:
    org_id: uuid.UUID
    project_id: uuid.UUID
    key_prefix: str
    created_key: bool
    policies: tuple[str, ...] = field(default=())
    # "name vN" for versions this run published while another version was already active.
    not_activated: tuple[str, ...] = field(default=())
    evaluation_results: int = 0


def _seed_quality(session: Session, project: Project, data: Mapping[str, Any]) -> int:
    sets: dict[str, EvaluationSet] = {}
    for entry in data.get("evaluation_sets", []):
        row = session.scalar(
            select(EvaluationSet).where(
                EvaluationSet.project_id == project.id, EvaluationSet.name == entry["name"]
            )
        )
        if row is None:
            row = EvaluationSet(org_id=project.org_id, project_id=project.id, name=entry["name"])
            session.add(row)
        row.task_class = entry["task_class"]
        row.version = int(entry["version"])
        row.scoring_method = entry["scoring_method"]
        row.item_count = int(entry["item_count"])
        sets[row.name] = row
    session.flush()

    added = 0
    for entry in data.get("quality_results", []):
        evaluation_set = sets[entry["evaluation_set"]]
        exists = session.scalar(
            select(QualityGateResult).where(
                QualityGateResult.evaluation_set_id == evaluation_set.id,
                QualityGateResult.evaluation_set_version == int(entry["evaluation_set_version"]),
                QualityGateResult.deployment_alias == entry["deployment_alias"],
                QualityGateResult.capability_version == int(entry["capability_version"]),
            )
        )
        if exists is not None:
            continue
        session.add(
            QualityGateResult(
                org_id=project.org_id,
                project_id=project.id,
                evaluation_set_id=evaluation_set.id,
                evaluation_set_version=int(entry["evaluation_set_version"]),
                deployment_alias=entry["deployment_alias"],
                capability_version=int(entry["capability_version"]),
                sample_count=int(entry["sample_count"]),
                pass_rate=Decimal(entry["pass_rate"]),
                evaluated_at=EVALUATED_AT,
                source="seed",
            )
        )
        added += 1
    session.flush()
    return added


def _pointer_was_managed(session: Session, project: Project, *events: str) -> bool:
    """True when this pointer has ever been set or cleared, by the seed or by an operator."""
    found = session.scalar(
        select(AuditEvent.id)
        .where(AuditEvent.project_id == project.id, AuditEvent.event.in_(events))
        .limit(1)
    )
    return found is not None


def _seed_policies(
    session: Session,
    project: Project,
    documents: Sequence[Mapping[str, Any]],
    facts: policies.CatalogFacts | None,
) -> tuple[list[str], list[str]]:
    published: list[str] = []
    not_activated: list[str] = []
    for document in documents:
        context = policies.build_context(session, project=project, document=document, facts=facts)
        result = policies.publish_policy(
            session,
            project=project,
            document=document,
            published_by=SEED_ACTOR,
            context=context,
        )
        published.append(result.name)
        policy = session.get(RoutingPolicy, result.policy_id)
        if policy is None:  # just created or found by publish_policy
            continue
        if policy.active_version_id is None:
            policies.activate_version(
                session,
                project=project,
                policy_name=result.name,
                version=result.version,
                actor=SEED_ACTOR,
            )
        elif result.created:
            not_activated.append(f"{result.name} v{result.version}")
    session.flush()

    if (
        project.default_policy_id is None
        and DEFAULT_POLICY in published
        and not _pointer_was_managed(session, project, "policy.default_set")
    ):
        policies.set_default_policy(
            session, project=project, policy_name=DEFAULT_POLICY, actor=SEED_ACTOR
        )
    if (
        project.shadow_policy_version_id is None
        and SHADOW_POLICY in published
        and not _pointer_was_managed(session, project, "policy.shadow_set", "policy.shadow_cleared")
    ):
        policy = session.scalar(
            select(RoutingPolicy).where(
                RoutingPolicy.project_id == project.id, RoutingPolicy.name == SHADOW_POLICY
            )
        )
        if policy is not None and policy.active_version_id is not None:
            active = session.get(RoutingPolicyVersion, policy.active_version_id)
            if active is not None:
                policies.set_shadow_version(
                    session,
                    project=project,
                    policy_name=SHADOW_POLICY,
                    version=active.version,
                    actor=SEED_ACTOR,
                )
    return published, not_activated


def load_seed_documents(seed_dir: Path = SEED_DATA) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    documents = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((seed_dir / "policies").glob("*.json"))
    ]
    quality = json.loads((seed_dir / "quality.json").read_text(encoding="utf-8"))
    return documents, quality


def seed_dev_data(
    engine: Engine,
    api_key: str,
    *,
    catalog: Mapping[str, Any] | None = None,
    seed_dir: Path = SEED_DATA,
) -> SeedSummary:
    if not is_valid_key_format(api_key):
        raise ValueError("DEV_SEED_API_KEY is not a valid virtual key (tx_<live|test>_<32+ chars>)")

    documents, quality = load_seed_documents(seed_dir)
    facts = policies.read_catalog_facts(catalog) if catalog is not None else None

    with Session(engine) as session, session.begin():
        if session.get(Organization, DEV_ORG_ID) is None:
            session.add(Organization(id=DEV_ORG_ID, name="Tenax Dev Organization", status="active"))
            session.flush()
        project = session.get(Project, DEV_PROJECT_ID)
        if project is None:
            project = Project(
                id=DEV_PROJECT_ID,
                org_id=DEV_ORG_ID,
                environment="development",
                name="dev",
                task_classes=list(DEV_TASK_CLASSES),
            )
            session.add(project)
            session.flush()

        digest = hash_key(api_key)
        existing = session.scalar(select(VirtualApiKey).where(VirtualApiKey.key_hash == digest))
        if existing is None:
            session.add(
                VirtualApiKey(
                    org_id=DEV_ORG_ID,
                    project_id=DEV_PROJECT_ID,
                    name="dev seed key",
                    key_prefix=key_prefix(api_key),
                    key_hash=digest,
                    scopes=list(DEV_KEY_SCOPES),
                )
            )

        results = _seed_quality(session, project, quality)
        published, not_activated = _seed_policies(session, project, documents, facts)

        return SeedSummary(
            org_id=DEV_ORG_ID,
            project_id=DEV_PROJECT_ID,
            key_prefix=key_prefix(api_key),
            created_key=existing is None,
            policies=tuple(published),
            not_activated=tuple(not_activated),
            evaluation_results=results,
        )


def run(settings: Settings, engine: Engine | None = None) -> int:
    if settings.app_env != "development":
        print("error: refusing to seed: APP_ENV is not 'development'.", file=sys.stderr)
        return 1
    if not settings.dev_seed_api_key:
        print("error: DEV_SEED_API_KEY is not set.", file=sys.stderr)
        return 1

    # A catalog that is configured but unreadable is an error, not a reason to
    # skip checking the policies against it.
    catalog: dict[str, Any] | None = None
    if settings.deployments_file is not None:
        try:
            catalog = policies.load_catalog(settings.deployments_file)
        except policies.PolicyError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    owned = engine is None
    db_engine = engine or create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    try:
        summary = seed_dev_data(db_engine, settings.dev_seed_api_key, catalog=catalog)
    except (ValueError, policies.PolicyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if owned:
            db_engine.dispose()

    state = "created" if summary.created_key else "already present"
    print(
        f"seeded development data: organization {summary.org_id}, project {summary.project_id}, "
        f"key {summary.key_prefix}... ({state}); policies: {', '.join(summary.policies)}"
    )
    if summary.not_activated:
        print(
            "note: published but not activated, because another version is already active: "
            f"{', '.join(summary.not_activated)} (see `python -m app.policy_cli activate`)"
        )
    return 0


def main() -> int:
    return run(Settings())


if __name__ == "__main__":
    raise SystemExit(main())
