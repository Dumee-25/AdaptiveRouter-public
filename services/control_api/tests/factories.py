"""Rows for tests that need a catalog without going through the API.

The API tests drive the same things over HTTP; these exist for the tests of the
policy lifecycle, the seed and the CLI, which work below it.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import (
    AliasDeployment,
    CapabilityProfile,
    Deployment,
    EvaluationSet,
    ModelAlias,
    Organization,
    Project,
    ProviderAccount,
    QualityGateResult,
    RateCard,
)

FULL = {
    "chat": True,
    "streaming": True,
    "stream_usage": True,
    "system_messages": True,
    "developer_role": True,
}


def add_organization(db: Session, name: str = "Acme") -> Organization:
    org = Organization(name=name, status="active")
    db.add(org)
    db.flush()
    return org


def add_project(
    db: Session,
    org: Organization,
    name: str = "dev",
    task_classes: tuple[str, ...] = ("general", "classify", "summarize"),
) -> Project:
    project = Project(
        org_id=org.id, environment="development", name=name, task_classes=list(task_classes)
    )
    db.add(project)
    db.flush()
    return project


def add_provider(
    db: Session,
    org: Organization,
    name: str = "mock-llm",
    *,
    vendor: str = "mock",
    base_url: str = "http://mock-llm:8090",
    status: str = "active",
    secret_sealed: bytes | None = None,
) -> ProviderAccount:
    account = ProviderAccount(
        id=uuid.uuid4(),
        org_id=org.id,
        name=name,
        provider_type="openai_compatible",
        vendor=vendor,
        base_url=base_url,
        status=status,
        secret_sealed=secret_sealed,
        secret_key_id="dev" if secret_sealed else None,
    )
    db.add(account)
    db.flush()
    return account


def add_deployment(
    db: Session,
    org: Organization,
    provider: ProviderAccount,
    name: str,
    *,
    model_id: str = "mock-llm-1",
    region: str | None = "eu-west",
    enabled: bool = True,
    capabilities: dict[str, bool] | None = None,
    context_window: int | None = 8192,
    max_output_tokens: int | None = 4096,
    rate: tuple[str, str] | None = ("0.10", "0.40"),
    latency: tuple[int, str] | None = (400, "10"),
    reliability: float | None = 0.9,
) -> Deployment:
    deployment = Deployment(
        id=uuid.uuid4(),
        org_id=org.id,
        provider_account_id=provider.id,
        name=name,
        model_id=model_id,
        region=region,
        region_verified=region is not None,
        enabled=enabled,
        capability_version=1,
        latency_prior=None
        if latency is None
        else {
            "ttfb_ms": latency[0],
            "ms_per_output_token": latency[1],
            "source": "admin_declared",
            "verified": False,
        },
        reliability_prior=reliability,
    )
    db.add(deployment)
    db.flush()
    db.add(
        CapabilityProfile(
            deployment_id=deployment.id,
            version=1,
            org_id=org.id,
            capabilities=dict(capabilities or FULL),
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            source="admin_declared",
        )
    )
    if rate is not None:
        db.add(
            RateCard(
                org_id=org.id,
                deployment_id=deployment.id,
                currency="USD",
                input_per_million=Decimal(rate[0]),
                output_per_million=Decimal(rate[1]),
                source="admin_declared",
                verified=False,
                valid_from=date(2026, 1, 1),
            )
        )
    db.flush()
    return deployment


def add_alias(
    db: Session, project: Project, alias: str, deployment: Deployment, *, priority: int = 0
) -> ModelAlias:
    model_alias = ModelAlias(org_id=project.org_id, project_id=project.id, alias=alias)
    db.add(model_alias)
    db.flush()
    db.add(
        AliasDeployment(
            alias_id=model_alias.id,
            deployment_id=deployment.id,
            org_id=project.org_id,
            project_id=project.id,
            priority=priority,
            approval_status="approved",
        )
    )
    db.flush()
    return model_alias


def standard_catalog(db: Session, org: Organization, project: Project) -> dict[str, Deployment]:
    """The four deployments the seeded policies route among, each under its own alias."""
    mock = add_provider(db, org, "mock-llm", vendor="mock")
    ollama = add_provider(
        db, org, "local-ollama", vendor="ollama", base_url="http://host.docker.internal:11434"
    )
    deployments = {
        "mock-economy": add_deployment(db, org, mock, "mock-economy", region="eu-west"),
        "mock-fast": add_deployment(db, org, mock, "mock-fast", region="eu-west"),
        "mock-premium": add_deployment(db, org, mock, "mock-premium", region="us-east"),
        "local": add_deployment(db, org, ollama, "local", region="local"),
    }
    for alias, deployment in deployments.items():
        add_alias(db, project, alias, deployment)
    return deployments


def add_evaluation_set(
    db: Session,
    project: Project,
    name: str = "support-classify-examples",
    *,
    task_class: str = "classify",
    version: int = 3,
) -> EvaluationSet:
    evaluation_set = EvaluationSet(
        org_id=project.org_id,
        project_id=project.id,
        name=name,
        task_class=task_class,
        version=version,
        scoring_method="exact_match",
        item_count=200,
    )
    db.add(evaluation_set)
    db.flush()
    return evaluation_set


def add_result(
    db: Session,
    project: Project,
    evaluation_set: EvaluationSet,
    deployment: Deployment,
    pass_rate: str,
    *,
    samples: int = 200,
    set_version: int | None = None,
    capability_version: int = 1,
) -> QualityGateResult:
    from datetime import UTC, datetime

    result = QualityGateResult(
        org_id=project.org_id,
        project_id=project.id,
        evaluation_set_id=evaluation_set.id,
        evaluation_set_version=set_version or evaluation_set.version,
        deployment_id=deployment.id,
        capability_version=capability_version,
        sample_count=samples,
        pass_rate=Decimal(pass_rate),
        evaluated_at=datetime(2026, 10, 1, tzinfo=UTC),
        source="seed",
    )
    db.add(result)
    db.flush()
    return result
