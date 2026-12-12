"""Test doubles and builders for Tenax Lab.

``FakeLabGateway`` stands in for the gateway's Lab endpoints. Its snapshot is read
from the test database the way the gateway reads it (each active alias's primary
deployment, its rate card and priors, and the quality evidence of the asked task
classes), so a result an evaluation run records shows up in the next snapshot, as
it does for real.
"""

import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import policies
from app.connect import primary_deployments
from app.lab.gateway import ExecuteAnswer, LabGatewayUnavailable, SnapshotAnswer
from app.models import (
    CapabilityProfile,
    EvaluationSet,
    Project,
    QualityGateResult,
    RateCard,
)

CAPTURED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def policy_document(
    name: str,
    aliases: list[str],
    *,
    strategy: str = "lowest_estimated_cost",
    gates: list[dict[str, Any]] | None = None,
    attempts: int = 2,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "name": name,
        "routing": {
            "strategy": strategy,
            "allowed_model_aliases": aliases,
            "output_token_estimate": {
                "source": "rolling_average",
                "min_samples": 5,
                "default_output_tokens": 20,
                "max_output_tokens_bound": 64,
            },
        },
        "constraints": {"deadline_ms": 20000, "quality_gates": gates or []},
        "reliability": {
            "max_total_attempts": attempts,
            "retry_transient_statuses": [429, 503],
            "fallback_before_first_byte": True,
            "timeout_connect_ms": 1000,
            "timeout_first_byte_ms": 5000,
        },
    }


def publish(engine: Engine, project_id: UUID, document: dict[str, Any]) -> None:
    with Session(engine) as session, session.begin():
        project = session.get(Project, project_id)
        assert project is not None
        result = policies.publish_policy(
            session, project=project, document=document, published_by="test"
        )
        policies.activate_version(
            session,
            project=project,
            policy_name=result.name,
            version=result.version,
            actor="test",
        )


def db_snapshot(engine: Engine, project_id: UUID, task_classes: list[str]) -> dict[str, Any]:
    with Session(engine) as session:
        project = session.get(Project, project_id)
        assert project is not None
        deployments = []
        for alias, (deployment, account) in sorted(
            primary_deployments(session, project_id).items()
        ):
            profile = session.scalar(
                select(CapabilityProfile).where(
                    CapabilityProfile.deployment_id == deployment.id,
                    CapabilityProfile.version == deployment.capability_version,
                )
            )
            rate = session.scalar(
                select(RateCard)
                .where(RateCard.deployment_id == deployment.id)
                .order_by(RateCard.valid_from.desc())
                .limit(1)
            )
            capabilities = dict(profile.capabilities) if profile else {}
            prior = deployment.latency_prior
            deployments.append(
                {
                    "alias": alias,
                    "provider": account.vendor,
                    "capabilities": {
                        "chat": bool(capabilities.get("chat")),
                        "streaming": bool(capabilities.get("streaming")),
                        "system_messages": bool(capabilities.get("system_messages")),
                        "developer_role": bool(capabilities.get("developer_role")),
                        "max_output_tokens": profile.max_output_tokens if profile else None,
                        "context_window": profile.context_window if profile else None,
                    },
                    "capability_version": deployment.capability_version,
                    "enabled": deployment.enabled,
                    "circuit_open": False,
                    "region": deployment.region,
                    "region_verified": deployment.region_verified,
                    "rate_card": None
                    if rate is None
                    else {
                        "currency": "USD",
                        "input_per_million": str(rate.input_per_million),
                        "output_per_million": str(rate.output_per_million),
                        "source": rate.source,
                        "verified": rate.verified,
                        "rate_card_id": str(rate.id),
                    },
                    "latency": None
                    if prior is None
                    else {
                        "ttfb_ms": prior["ttfb_ms"],
                        "ms_per_output_token": str(prior["ms_per_output_token"]),
                        "source": prior["source"],
                        "verified": prior["verified"],
                    },
                    "reliability": deployment.reliability_prior,
                    "deployment_id": str(deployment.id),
                    "deployment_name": deployment.name,
                    "model_id": deployment.model_id,
                    "provider_type": account.provider_type,
                    "host": urlsplit(account.base_url).hostname,
                }
            )
        evidence: dict[str, Any] = {}
        for task_class in task_classes:
            sets = session.scalars(
                select(EvaluationSet).where(
                    EvaluationSet.project_id == project_id, EvaluationSet.task_class == task_class
                )
            ).all()
            results = [
                {
                    "evaluation_set": evaluation_set.name,
                    "evaluation_set_version": row.evaluation_set_version,
                    "deployment_id": str(row.deployment_id),
                    "capability_version": row.capability_version,
                    "sample_count": row.sample_count,
                    "pass_rate": str(row.pass_rate),
                    "evaluated_at": row.evaluated_at.isoformat(),
                }
                for evaluation_set in sets
                for row in session.scalars(
                    select(QualityGateResult).where(
                        QualityGateResult.evaluation_set_id == evaluation_set.id
                    )
                )
            ]
            evidence[task_class] = {
                "evaluation_sets": [
                    {
                        "name": s.name,
                        "version": s.version,
                        "task_class": s.task_class,
                        "scoring_method": s.scoring_method,
                    }
                    for s in sets
                ],
                "quality_results": results,
            }
        return {
            "schema_version": 1,
            "captured_at": CAPTURED_AT.isoformat(),
            "deployments": deployments,
            "evidence": evidence,
        }


Responder = Callable[[Mapping[str, Any]], str | None]


class FakeLabGateway:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.allowed_hosts: set[str] = {"mock-llm"}
        self.calls: list[dict[str, Any]] = []
        self.down = False
        self.refuse: str | None = None
        self.responder: Responder = lambda payload: "ok"
        self.cost = Decimal("0.0001")

    def snapshot(
        self, *, org_id: UUID, project_id: UUID, task_classes: list[str]
    ) -> SnapshotAnswer:
        if self.down:
            raise LabGatewayUnavailable("down")
        with Session(self.engine) as session:
            project = session.get(Project, project_id)
            if project is None or project.org_id != org_id:
                return SnapshotAnswer(found=False)
        document = db_snapshot(self.engine, project_id, task_classes)
        allowed = frozenset(
            UUID(entry["deployment_id"])
            for entry in document["deployments"]
            if entry["host"] in self.allowed_hosts
        )
        return SnapshotAnswer(found=True, snapshot=document, live_allowed=allowed)

    def execute(self, payload: Mapping[str, Any]) -> ExecuteAnswer:
        if self.down:
            raise LabGatewayUnavailable("down")
        self.calls.append(dict(payload))
        if self.refuse is not None:
            return ExecuteAnswer(status="refused", code=self.refuse)
        target = payload["targets"][0]
        return ExecuteAnswer(
            status="succeeded",
            request_id=f"req_{uuid.uuid4().hex}",
            served_alias=target["alias"],
            served_deployment_id=UUID(target["deployment_id"]),
            attempts=1,
            cost_usd=self.cost,
            input_tokens=10,
            output_tokens=2,
            ttfb_ms=40 if payload.get("stream") else None,
            duration_ms=120,
            content=self.responder(payload),
        )
