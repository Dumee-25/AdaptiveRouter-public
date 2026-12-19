"""The served routing decision, as stored (SPEC.md section 7.7).

Written in the same transaction as the request's ledger row (``Ledger.begin``),
so every governed request has its decision: it cannot be dropped under load the
way the off-path telemetry can (ADR 0034). Stored decisions are never rewritten.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ServedDecision:
    route_id: UUID
    request_id: str
    org_id: UUID
    project_id: UUID
    policy_version_id: UUID
    task_class: str
    strategy: str
    selected_alias: str | None
    # The deployment the alias resolved to at decision time (a record, not a reference).
    selected_deployment_id: UUID | None
    reason: str
    schema_version: int
    # Decision.to_dict(): every number the engine computed, as of decision time.
    explanation: dict[str, Any]
    margin: dict[str, Any] | None
    evaluation_ms: float


def decision_values(record: ServedDecision) -> dict[str, Any]:
    """The ``routing_decisions`` row for a decision."""
    return {
        "id": record.route_id,
        "request_id": record.request_id,
        "org_id": record.org_id,
        "project_id": record.project_id,
        "policy_version_id": record.policy_version_id,
        "task_class": record.task_class,
        "strategy": record.strategy,
        "selected_alias": record.selected_alias,
        "selected_deployment_id": record.selected_deployment_id,
        "reason": record.reason,
        "schema_version": record.schema_version,
        "candidate_snapshot": record.explanation,
        "margin": record.margin,
        "evaluation_ms": Decimal(f"{record.evaluation_ms:.3f}"),
        "created_at": datetime.now(UTC),
    }
