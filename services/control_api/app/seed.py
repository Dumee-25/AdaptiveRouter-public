"""Development seed: a synthetic organization, its catalog, a key, policies and evidence.

``python -m app.seed`` (the Compose ``seed`` job) makes the local stack usable
without anyone having to click through the management plane first. It refuses to
run unless ``APP_ENV=development``, is idempotent, and never prints a secret.

It creates, for one organization and project:

- a signed-in-able owner (``DEV_ADMIN_EMAIL`` / ``DEV_ADMIN_PASSWORD``);
- provider accounts and deployments from ``seed_data/catalog.json``, each
  deployment reachable through an alias of the same name;
- a virtual key (``DEV_SEED_API_KEY``);
- synthetic quality evidence and the policies in ``seed_data/policies``;
- the synthetic evaluation sets in ``seed_data/evaluations`` (Tenax Lab), their
  items sealed for the Lab worker like any others, created once and never
  overwritten, so a version an operator uploads or a purge stays as left.

Re-running never overrides an operator's choices: rows that exist are left as
they are, a policy that already has an active version keeps it, and a default or
shadow pointer that has ever been set or cleared stays as left.

The provider accounts are marked ``active`` without a probe, because this job
runs before the gateway starts. ``POST /api/v1/providers/{id}/test`` verifies
them through the real path. The quality results are **synthetic fixtures**, not
measurements of any model, labelled ``source = 'seed'``; Tenax Lab's evaluation runs
record measured ones (``source = 'lab'``).
"""

import json
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from tenax_security.lab_data import LabDataSealer, lab_sealer_from_config
from tenax_security.vault import CredentialSealer, VaultError, sealer_from_config
from tenax_security.virtual_keys import hash_key, is_valid_key_format, key_prefix

from app import policies
from app.connect import apply_credential, seal_credential
from app.db import create_db_engine
from app.identity.passwords import PasswordService
from app.lab import evaluations as lab_evaluations
from app.lab.scoring import check_expected
from app.models import (
    AliasDeployment,
    AuditEvent,
    CapabilityProfile,
    Deployment,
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
from app.settings import Settings

# Stable IDs, so re-running the seed (and tests that rely on them) can depend on them.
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
SEEDED_ON = date(2026, 10, 1)


def provider_account_id(name: str) -> uuid.UUID:
    return uuid.uuid5(_NAMESPACE, f"provider-account/{name}")


def deployment_id(name: str) -> uuid.UUID:
    return uuid.uuid5(_NAMESPACE, f"deployment/{name}")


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
    provider_accounts: int = 0
    deployments: int = 0
    admin_email: str | None = None
    created_admin: bool = False
    evaluation_sets: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class SeedOptions:
    api_key: str
    admin_email: str | None = None
    admin_password: str | None = None
    # The development credential the mock upstream expects, by the name the catalog gives it.
    credentials: Mapping[str, str] = field(default_factory=dict)


# --- identity -------------------------------------------------------------------------------


def _seed_admin(
    session: Session, options: SeedOptions, passwords: PasswordService | None
) -> tuple[str | None, bool]:
    if not options.admin_email or not options.admin_password or passwords is None:
        return None, False
    email = options.admin_email.strip().lower()
    user = session.scalar(select(User).where(User.email == email))
    created = user is None
    if user is None:
        user = User(
            email=email,
            password_hash=passwords.hash(options.admin_password),
            display_name="Development administrator",
            status="active",
            failed_login_count=0,
        )
        session.add(user)
        session.flush()
    membership = session.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.org_id == DEV_ORG_ID,
            OrganizationMembership.user_id == user.id,
        )
    )
    if membership is None:
        session.add(OrganizationMembership(org_id=DEV_ORG_ID, user_id=user.id, role="owner"))
    return email, created


# --- the catalog -----------------------------------------------------------------------------


def _seed_catalog(
    session: Session,
    catalog: Mapping[str, Any],
    options: SeedOptions,
    sealer: CredentialSealer,
) -> tuple[int, int]:
    accounts: dict[str, ProviderAccount] = {}
    added_accounts = 0
    for entry in catalog.get("provider_accounts", []):
        name = str(entry["name"])
        account = session.scalar(
            select(ProviderAccount).where(
                ProviderAccount.org_id == DEV_ORG_ID, ProviderAccount.name == name
            )
        )
        if account is None:
            account = ProviderAccount(
                id=provider_account_id(name),
                org_id=DEV_ORG_ID,
                name=name,
                provider_type=str(entry.get("provider_type", "openai_compatible")),
                vendor=str(entry["vendor"]),
                base_url=str(entry["base_url"]).rstrip("/"),
                status="active",
            )
            secret = options.credentials.get(str(entry.get("credential", "")))
            if secret:
                apply_credential(
                    account,
                    seal_credential(
                        sealer, org_id=DEV_ORG_ID, provider_account_id=account.id, secret=secret
                    ),
                    now=EVALUATED_AT,
                )
            session.add(account)
            session.flush()
            added_accounts += 1
        accounts[name] = account

    added_deployments = 0
    for entry in catalog.get("deployments", []):
        name = str(entry["name"])
        existing = session.scalar(
            select(Deployment).where(Deployment.org_id == DEV_ORG_ID, Deployment.name == name)
        )
        if existing is not None:
            continue
        timeouts = entry.get("timeouts", {})
        deployment = Deployment(
            id=deployment_id(name),
            org_id=DEV_ORG_ID,
            provider_account_id=accounts[str(entry["provider_account"])].id,
            name=name,
            model_id=str(entry["model_id"]),
            region=entry.get("region"),
            region_verified=bool(entry.get("region_verified", False)),
            enabled=True,
            capability_version=1,
            connect_timeout_seconds=timeouts.get("connect_seconds"),
            first_byte_timeout_seconds=timeouts.get("first_byte_seconds"),
            stream_idle_timeout_seconds=timeouts.get("stream_idle_seconds"),
            request_deadline_seconds=timeouts.get("request_deadline_seconds"),
            latency_prior=entry.get("latency_prior"),
            reliability_prior=entry.get("reliability_prior"),
            max_concurrency=entry.get("max_concurrency"),
            rate_limit_rpm=entry.get("rate_limit_rpm"),
        )
        session.add(deployment)
        session.flush()
        session.add(
            CapabilityProfile(
                deployment_id=deployment.id,
                version=1,
                org_id=DEV_ORG_ID,
                capabilities=dict(entry["capabilities"]),
                context_window=entry.get("context_window"),
                max_output_tokens=entry.get("max_output_tokens"),
                source="admin_declared",
            )
        )
        rate = entry.get("rate_card")
        if rate is not None:
            session.add(
                RateCard(
                    org_id=DEV_ORG_ID,
                    deployment_id=deployment.id,
                    currency=rate["currency"],
                    input_per_million=Decimal(rate["input_per_million"]),
                    output_per_million=Decimal(rate["output_per_million"]),
                    source=rate["source"],
                    verified=bool(rate.get("verified", False)),
                    valid_from=SEEDED_ON,
                )
            )
        added_deployments += 1
    session.flush()
    return added_accounts, added_deployments


def _seed_aliases(session: Session, project: Project, catalog: Mapping[str, Any]) -> None:
    """Each deployment is reachable through an alias of its own name."""
    for entry in catalog.get("deployments", []):
        alias_name = str(entry["name"])
        alias = session.scalar(
            select(ModelAlias).where(
                ModelAlias.project_id == project.id, ModelAlias.alias == alias_name
            )
        )
        if alias is not None:
            continue
        alias = ModelAlias(org_id=project.org_id, project_id=project.id, alias=alias_name)
        session.add(alias)
        session.flush()
        session.add(
            AliasDeployment(
                alias_id=alias.id,
                deployment_id=deployment_id(alias_name),
                org_id=project.org_id,
                project_id=project.id,
                priority=0,
                approval_status="approved",
            )
        )
    session.flush()


# --- evidence and policies -----------------------------------------------------------------------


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
        elif row.content_digest is not None or row.items_purged_at is not None:
            # Managed through Tenax Lab since (items uploaded or purged): leave it be.
            sets[row.name] = row
            continue
        row.task_class = entry["task_class"]
        row.version = int(entry["version"])
        row.scoring_method = entry["scoring_method"]
        row.item_count = int(entry["item_count"])
        sets[row.name] = row
    session.flush()

    known = set(session.scalars(select(Deployment.id).where(Deployment.org_id == project.org_id)))
    added = 0
    for entry in data.get("quality_results", []):
        evaluation_set = sets[entry["evaluation_set"]]
        target = deployment_id(entry["deployment"])
        if target not in known:
            raise ValueError(
                f"quality.json has a result for deployment {entry['deployment']!r}, "
                "which catalog.json does not define"
            )
        exists = session.scalar(
            select(QualityGateResult).where(
                QualityGateResult.evaluation_set_id == evaluation_set.id,
                QualityGateResult.evaluation_set_version == int(entry["evaluation_set_version"]),
                QualityGateResult.deployment_id == target,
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
                deployment_id=target,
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


def _seed_lab_sets(
    session: Session, project: Project, seed_dir: Path, sealer: LabDataSealer | None
) -> tuple[str, ...]:
    """Synthetic evaluation sets with sealed items. Created once, never overwritten."""
    created: list[str] = []
    for path in sorted((seed_dir / "evaluations").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        exists = session.scalar(
            select(EvaluationSet.id).where(
                EvaluationSet.project_id == project.id, EvaluationSet.name == data["name"]
            )
        )
        if exists is not None:
            continue
        if sealer is None:
            raise ValueError(
                "evaluation sets need Lab data keys (DEV_ENCRYPTION_KEY in development)"
            )
        items = []
        for item in data["items"]:
            check_expected(data["scoring_method"], item["expected"])
            items.append(lab_evaluations.ItemContent(str(item["input"]), item["expected"]))
        row = EvaluationSet(
            org_id=project.org_id,
            project_id=project.id,
            name=data["name"],
            task_class=data["task_class"],
            version=1,
            scoring_method=data["scoring_method"],
            item_count=0,
            synthetic=bool(data["synthetic"]),
            pass_bar=Decimal(data["pass_bar"]) if data.get("pass_bar") else None,
            min_samples=data.get("min_samples"),
            max_output_tokens=data.get("max_output_tokens"),
            created_at=EVALUATED_AT,
        )
        session.add(row)
        session.flush()
        lab_evaluations.store_version(
            session,
            sealer,
            row,
            version=1,
            instructions=data.get("instructions"),
            items=items,
            now=EVALUATED_AT,
        )
        created.append(row.name)
    session.flush()
    return tuple(created)


def _pointer_was_managed(session: Session, project: Project, *events: str) -> bool:
    """True when this pointer has ever been set or cleared, by the seed or by an operator."""
    found = session.scalar(
        select(AuditEvent.id)
        .where(AuditEvent.project_id == project.id, AuditEvent.event.in_(events))
        .limit(1)
    )
    return found is not None


def _seed_policies(
    session: Session, project: Project, documents: Sequence[Mapping[str, Any]]
) -> tuple[list[str], list[str]]:
    published: list[str] = []
    not_activated: list[str] = []
    for document in documents:
        result = policies.publish_policy(
            session, project=project, document=document, published_by=SEED_ACTOR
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


def load_seed_data(
    seed_dir: Path = SEED_DATA,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    documents = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((seed_dir / "policies").glob("*.json"))
    ]
    quality = json.loads((seed_dir / "quality.json").read_text(encoding="utf-8"))
    catalog = json.loads((seed_dir / "catalog.json").read_text(encoding="utf-8"))
    return documents, quality, catalog


def seed_dev_data(
    engine: Engine,
    options: SeedOptions,
    *,
    sealer: CredentialSealer,
    passwords: PasswordService | None = None,
    seed_dir: Path = SEED_DATA,
    lab_sealer: LabDataSealer | None = None,
) -> SeedSummary:
    if not is_valid_key_format(options.api_key):
        raise ValueError("DEV_SEED_API_KEY is not a valid virtual key (tx_<live|test>_<32+ chars>)")

    documents, quality, catalog = load_seed_data(seed_dir)
    api_key = options.api_key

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

        admin_email, created_admin = _seed_admin(session, options, passwords)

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

        accounts, deployments = _seed_catalog(session, catalog, options, sealer)
        _seed_aliases(session, project, catalog)
        results = _seed_quality(session, project, quality)
        lab_sets = _seed_lab_sets(session, project, seed_dir, lab_sealer)
        published, not_activated = _seed_policies(session, project, documents)

        return SeedSummary(
            org_id=DEV_ORG_ID,
            project_id=DEV_PROJECT_ID,
            key_prefix=key_prefix(api_key),
            created_key=existing is None,
            policies=tuple(published),
            not_activated=tuple(not_activated),
            evaluation_results=results,
            provider_accounts=accounts,
            deployments=deployments,
            admin_email=admin_email,
            created_admin=created_admin,
            evaluation_sets=lab_sets,
        )


def run(settings: Settings, engine: Engine | None = None) -> int:
    if settings.app_env != "development":
        print("error: refusing to seed: APP_ENV is not 'development'.", file=sys.stderr)
        return 1
    if not settings.dev_seed_api_key:
        print("error: DEV_SEED_API_KEY is not set.", file=sys.stderr)
        return 1
    try:
        sealer = sealer_from_config(
            public_keys_json=settings.credential_public_keys,
            active_key_id=settings.credential_active_key_id,
            dev_secret=settings.dev_encryption_key,
            allow_dev_key=True,
        )
    except VaultError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    lab_sealer: LabDataSealer | None = None
    if settings.lab_data_public_keys or settings.dev_encryption_key:
        try:
            lab_sealer = lab_sealer_from_config(
                public_keys_json=settings.lab_data_public_keys,
                active_key_id=settings.lab_data_active_key_id,
                dev_secret=settings.dev_encryption_key,
                allow_dev_key=True,
            )
        except VaultError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    passwords = PasswordService(
        time_cost=settings.argon2_time_cost,
        memory_kib=settings.argon2_memory_kib,
        parallelism=settings.argon2_parallelism,
    )
    options = SeedOptions(
        api_key=settings.dev_seed_api_key,
        admin_email=settings.dev_admin_email,
        admin_password=settings.dev_admin_password,
        credentials=(
            {"dev_mock_provider_key": settings.dev_mock_provider_key}
            if settings.dev_mock_provider_key
            else {}
        ),
    )

    owned = engine is None
    db_engine = engine or create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    try:
        summary = seed_dev_data(
            db_engine, options, sealer=sealer, passwords=passwords, lab_sealer=lab_sealer
        )
    except (ValueError, policies.PolicyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if owned:
            db_engine.dispose()

    state = "created" if summary.created_key else "already present"
    print(
        f"seeded development data: organization {summary.org_id}, project {summary.project_id}, "
        f"key {summary.key_prefix}... ({state}); "
        f"{summary.provider_accounts} provider accounts and {summary.deployments} deployments "
        f"added; policies: {', '.join(summary.policies)}"
    )
    if summary.evaluation_sets:
        print(f"evaluation sets created (synthetic): {', '.join(summary.evaluation_sets)}")
    if summary.admin_email:
        print(f"sign-in: {summary.admin_email} (owner of the development organization)")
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
