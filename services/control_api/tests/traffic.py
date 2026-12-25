"""Ledger rows as the gateway writes them, for the Insights tests.

The gateway is tested against PostgreSQL elsewhere (and the smoke test reads its
records back through Insights); here the rows are written directly so each test
controls exactly what exists.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, TypedDict

from sqlalchemy.orm import Session

from app.models import (
    BudgetReservation,
    CostObservation,
    InferenceRequest,
    RoutingDecision,
    RoutingPolicy,
    RoutingPolicyVersion,
    ShadowDecision,
    UpstreamAttempt,
    UsageObservation,
)


class Owner(TypedDict):
    """The organization and project a record belongs to."""

    org_id: uuid.UUID
    project_id: uuid.UUID


def owner_of(org: dict[str, Any], project: dict[str, Any]) -> Owner:
    return Owner(org_id=uuid.UUID(org["id"]), project_id=uuid.UUID(project["id"]))


@dataclass
class Call:
    """One attempt. ``cost`` None means no cost observation (no rate card)."""

    alias: str = "mock-fast"
    kind: str = "initial"
    outcome: str = "succeeded"
    provider: str = "mock"
    deployment_id: uuid.UUID | None = None
    error_type: str | None = None
    response_status: int | None = 200
    # (input, output) tokens, or None for no usage observation.
    tokens: tuple[int, int] | None = (10, 20)
    tokens_reported: bool = True
    cost: str | None = "0.00001"
    cost_uncertain: bool = False
    rate_card_id: uuid.UUID | None = None
    offset_ms: int = 0
    first_byte_ms: int | None = 50
    duration_ms: int | None = 100
    reservation: str | None = None
    reservation_state: str = "settled"

    @classmethod
    def skipped(cls, alias: str, reason: str, **extra: Any) -> "Call":
        return cls(
            alias=alias,
            kind=extra.pop("kind", "fallback"),
            outcome="skipped",
            error_type=reason,
            response_status=None,
            tokens=None,
            cost=None,
            first_byte_ms=None,
            duration_ms=None,
            **extra,
        )

    @classmethod
    def failed(cls, alias: str, error: str = "unavailable", **extra: Any) -> "Call":
        values: dict[str, Any] = {
            "outcome": "failed",
            "error_type": error,
            "response_status": 503,
            "tokens": None,
            "cost": None,
            "first_byte_ms": None,
            "duration_ms": 30,
        }
        values.update(extra)
        return cls(alias=alias, **values)


@dataclass
class Decided:
    """A routing decision record; ``candidates`` maps alias -> (estimated cost, latency)."""

    selected: str | None = "mock-fast"
    candidates: dict[str, tuple[str | None, int | None]] = field(
        default_factory=lambda: {"mock-fast": ("0.00002", 300), "mock-premium": ("0.0001", 200)}
    )
    policy_version_id: uuid.UUID | None = None
    reason: str = "highest_score"
    reliability: float | None = None


def explanation(decided: Decided, task_class: str = "general") -> dict[str, Any]:
    candidates = []
    for alias, (cost, latency) in decided.candidates.items():
        candidate: dict[str, Any] = {"deployment": alias, "provider": "mock", "eligible": True}
        if cost is not None:
            candidate["estimated_cost_usd"] = cost
        if latency is not None:
            candidate["predicted_latency_ms"] = latency
        if decided.reliability is not None:
            candidate["reliability"] = decided.reliability
        candidate["score"] = 0.8 if alias == decided.selected else 0.7
        candidates.append(candidate)
    ranking = [decided.selected] if decided.selected else []
    ranking += [alias for alias in decided.candidates if alias != decided.selected]
    out: dict[str, Any] = {
        "schema_version": 2,
        "policy": {"name": "default", "version": 1},
        "strategy": "weighted",
        "task_class": task_class,
        "selected_deployment": decided.selected,
        "selection_reason": decided.reason,
        "ranking": ranking,
        "estimates": {"input_tokens": {"tokens": 12, "source": "gateway_estimate"}},
        "candidates": candidates,
        "evaluation_ms": 0.25,
        "selected_score": 0.8,
    }
    if len(ranking) > 1:
        out["margin"] = {
            "runner_up_deployment": ranking[1],
            "score_margin": 0.1,
            "flip_conditions": [
                {"objective": "cost", "achievable": True, "runner_up_needs": {"cost_usd": "0"}}
            ],
        }
    return out


def add_request(
    db: Session,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    started_at: datetime,
    calls: list[Call] | None = None,
    status: str | None = None,
    duration_ms: int | None = 150,
    error_code: str | None = None,
    key_id: uuid.UUID | None = None,
    policy_version_id: uuid.UUID | None = None,
    task_class: str = "general",
    streamed: bool = False,
    decided: Decided | None = None,
    record_decision: bool = True,
    origin: str = "api",
    canary: tuple[uuid.UUID, str] | None = None,
) -> InferenceRequest:
    """One request and everything recorded about it, committed."""
    calls = [Call()] if calls is None else calls
    sent = [call for call in calls if call.outcome != "skipped"]
    winner = next((call for call in sent if call.outcome == "succeeded"), None)
    status = status or ("succeeded" if winner is not None else "failed")
    costs = [Decimal(call.cost) for call in sent if call.cost is not None]
    row = InferenceRequest(
        id=uuid.uuid4(),
        request_id=f"req_{uuid.uuid4().hex}",
        org_id=org_id,
        project_id=project_id,
        key_id=key_id,
        policy_version_id=policy_version_id,
        requested_model="tenax/auto",
        task_class=task_class,
        streamed=streamed,
        origin=origin,
        canary_id=None if canary is None else canary[0],
        canary_arm=None if canary is None else canary[1],
        status=status,
        error_code=error_code,
        attempt_count=len(sent),
        served_alias=None if winner is None else winner.alias,
        served_deployment_id=None if winner is None else winner.deployment_id,
        cost_usd=sum(costs, Decimal(0)) if costs else None,
        cost_uncertain=any(call.cost_uncertain for call in sent if call.cost is not None),
        started_at=started_at,
        ended_at=None if duration_ms is None else started_at + timedelta(milliseconds=duration_ms),
        duration_ms=duration_ms,
    )
    db.add(row)
    db.flush()
    for ordinal, call in enumerate(calls, start=1):
        attempt_start = started_at + timedelta(milliseconds=call.offset_ms)
        attempt = UpstreamAttempt(
            id=uuid.uuid4(),
            org_id=org_id,
            project_id=project_id,
            request_id=row.id,
            ordinal=ordinal,
            kind=call.kind,
            outcome=call.outcome,
            alias=call.alias,
            deployment_id=call.deployment_id,
            provider=call.provider,
            response_status=call.response_status,
            error_type=call.error_type,
            usage_status="none"
            if call.tokens is None
            else ("reported" if call.tokens_reported else "uncertain"),
            started_at=attempt_start,
            ended_at=None
            if call.duration_ms is None
            else attempt_start + timedelta(milliseconds=call.duration_ms),
            first_byte_ms=call.first_byte_ms,
            duration_ms=call.duration_ms,
        )
        db.add(attempt)
        db.flush()
        if call.tokens is not None:
            db.add(
                UsageObservation(
                    org_id=org_id,
                    project_id=project_id,
                    attempt_id=attempt.id,
                    input_tokens=call.tokens[0],
                    output_tokens=call.tokens[1],
                    total_tokens=sum(call.tokens),
                    source="provider_reported" if call.tokens_reported else "gateway_upper_bound",
                    confidence="reported" if call.tokens_reported else "upper_bound",
                )
            )
        if call.cost is not None:
            db.add(
                CostObservation(
                    org_id=org_id,
                    project_id=project_id,
                    attempt_id=attempt.id,
                    rate_card_id=call.rate_card_id,
                    amount_usd=Decimal(call.cost),
                    currency="USD",
                    source="reservation_upper_bound"
                    if call.cost_uncertain
                    else "calculated_from_reported_usage",
                    uncertain=call.cost_uncertain,
                )
            )
        if call.reservation is not None:
            db.add(
                BudgetReservation(
                    org_id=org_id,
                    project_id=project_id,
                    request_id=row.id,
                    attempt_ordinal=ordinal,
                    reserved_usd=Decimal(call.reservation),
                    settled_usd=None
                    if call.reservation_state != "settled"
                    else Decimal(call.cost or 0),
                    state=call.reservation_state,
                    allocations=[],
                    expires_at=attempt_start + timedelta(minutes=5),
                    settled_at=attempt_start if call.reservation_state == "settled" else None,
                )
            )
    if record_decision:
        decided = decided or Decided(selected=calls[0].alias if calls else None)
        db.add(
            RoutingDecision(
                id=row.id,
                request_id=row.request_id,
                org_id=org_id,
                project_id=project_id,
                policy_version_id=decided.policy_version_id or policy_version_id,
                task_class=task_class,
                strategy="weighted",
                selected_alias=decided.selected,
                selected_deployment_id=calls[0].deployment_id if calls else None,
                reason=decided.reason,
                schema_version=2,
                candidate_snapshot=explanation(decided, task_class),
                margin=explanation(decided, task_class).get("margin"),
                evaluation_ms=Decimal("0.250"),
                created_at=started_at,
            )
        )
    committed: InferenceRequest = _committed(db, row)
    return committed


def _committed(db: Session, row: Any) -> Any:
    """Commit, and keep the row's values readable after the session closes."""
    db.commit()
    db.refresh(row)
    db.expunge(row)
    return row


def add_shadow(
    db: Session,
    request: InferenceRequest,
    *,
    version_id: uuid.UUID,
    would_select: str | None,
    served: str | None,
    cost: str | None = "0.00001",
    latency_ms: int | None = 250,
    created_at: datetime | None = None,
) -> ShadowDecision:
    shadow = ShadowDecision(
        request_id=request.request_id,
        org_id=request.org_id,
        project_id=request.project_id,
        shadow_policy_version_id=version_id,
        would_select_alias=would_select,
        would_select_deployment_id=None,
        served_alias=served,
        served_deployment_id=None,
        candidate_snapshot=explanation(Decided(selected=would_select)),
        estimated_cost_usd=None if cost is None else Decimal(cost),
        predicted_latency_ms=latency_ms,
        evaluation_ms=Decimal("0.100"),
        created_at=created_at or request.started_at,
    )
    db.add(shadow)
    committed: ShadowDecision = _committed(db, shadow)
    return committed


def add_policy_version(
    db: Session, org_id: uuid.UUID, project_id: uuid.UUID, name: str, version: int = 1
) -> RoutingPolicyVersion:
    policy = db.query(RoutingPolicy).filter_by(project_id=project_id, name=name).one_or_none()
    if policy is None:
        policy = RoutingPolicy(org_id=org_id, project_id=project_id, name=name)
        db.add(policy)
        db.flush()
    row = RoutingPolicyVersion(
        org_id=org_id,
        project_id=project_id,
        policy_id=policy.id,
        version=version,
        document={"name": name},
        document_hash=uuid.uuid4().hex,
        published_by="tests",
    )
    db.add(row)
    committed: RoutingPolicyVersion = _committed(db, row)
    return committed
