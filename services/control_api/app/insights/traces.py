"""The Decision Explorer: requests, and one request's attempts, cost and decision.

A request is found by the gateway's ``req_...`` id; its organization comes from the
row and is checked against the caller's membership, so a request of another
organization is answered exactly like one that does not exist.
"""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.connect import money
from app.errors import ApiError, ErrorCode, forbidden, not_found
from app.identity.deps import AuthContext, authorize_org
from app.identity.rbac import Permission
from app.insights.common import (
    Scope,
    Window,
    deployment_names,
    deployment_ref,
    key_names,
    key_ref,
    policy_ref,
    policy_versions,
    project_names,
    project_ref,
    request_filters,
    utc,
)
from app.insights.schemas import (
    AttemptOut,
    CanaryRef,
    CandidateOut,
    CostOut,
    DecisionOut,
    DecisionView,
    InsightsWindow,
    MarginOut,
    RateCardRef,
    RequestList,
    RequestOrigin,
    RequestStatus,
    RequestSummary,
    RequestTrace,
    ReservationOut,
    ShadowDecisionOut,
    SortField,
    SortOrder,
    TokenEstimateOut,
    UsageOut,
)
from app.models import (
    BudgetReservation,
    CostObservation,
    InferenceRequest,
    RateCard,
    RoutingDecision,
    RoutingPolicy,
    RoutingPolicyVersion,
    ShadowDecision,
    UpstreamAttempt,
    UsageObservation,
)

R, A = InferenceRequest, UpstreamAttempt

# The gateway's request ids: req_ and 32 hex characters (SPEC.md 5.5).
REQUEST_ID_PATTERN = r"^req_[0-9a-f]{32}$"


@dataclass(frozen=True, slots=True)
class RequestFilters:
    project_id: UUID | None = None
    key_id: UUID | None = None
    status: RequestStatus | None = None
    # The request's error code, or the error type of any of its attempts.
    error: str | None = None
    task_class: str | None = None
    # A provider any of its calls went to.
    provider: str | None = None
    # The alias that served it.
    alias: str | None = None
    # The name of the policy it was routed under (any version).
    policy: str | None = None
    request_id: str | None = None
    has_fallback: bool | None = None
    origin: RequestOrigin | None = None


def _sent_attempt(*condition: sa.ColumnElement[bool]) -> sa.Exists:
    return sa.select(A.id).where(A.request_id == R.id, A.outcome != "skipped", *condition).exists()


def _filter_clauses(scope: Scope, filters: RequestFilters) -> list[sa.ColumnElement[bool]]:
    where: list[sa.ColumnElement[bool]] = []
    if filters.key_id is not None:
        where.append(R.key_id == filters.key_id)
    if filters.status is not None:
        where.append(R.status == filters.status)
    if filters.error is not None:
        where.append(
            sa.or_(
                R.error_code == filters.error,
                sa.select(A.id).where(A.request_id == R.id, A.error_type == filters.error).exists(),
            )
        )
    if filters.task_class is not None:
        where.append(R.task_class == filters.task_class)
    if filters.provider is not None:
        where.append(_sent_attempt(A.provider == filters.provider))
    if filters.alias is not None:
        where.append(R.served_alias == filters.alias)
    if filters.policy is not None:
        versions = (
            sa.select(RoutingPolicyVersion.id)
            .join(RoutingPolicy, RoutingPolicy.id == RoutingPolicyVersion.policy_id)
            .where(RoutingPolicy.org_id == scope.org_id, RoutingPolicy.name == filters.policy)
        )
        where.append(R.policy_version_id.in_(versions))
    if filters.request_id is not None:
        where.append(R.request_id == filters.request_id)
    if filters.origin is not None:
        where.append(R.origin == filters.origin)
    if filters.has_fallback is True:
        where.append(_sent_attempt(A.kind == "fallback"))
    elif filters.has_fallback is False:
        where.append(~_sent_attempt(A.kind == "fallback"))
    return where


_SORT_COLUMNS: dict[SortField, Any] = {
    "started_at": R.started_at,
    "duration_ms": R.duration_ms,
    "cost_usd": R.cost_usd,
}


def list_requests(
    db: Session,
    scope: Scope,
    window: Window,
    filters: RequestFilters,
    *,
    sort: SortField,
    order: SortOrder,
    limit: int,
    offset: int,
) -> RequestList:
    keys_visible = scope.may(Permission.KEYS_READ)
    spend_visible = scope.may(Permission.SPEND_READ)
    if filters.key_id is not None and not keys_visible:
        raise forbidden()
    if sort == "cost_usd" and not spend_visible:
        raise forbidden()

    where = [*request_filters(scope, window), *_filter_clauses(scope, filters)]
    total = int(db.scalar(sa.select(sa.func.count(R.id)).where(*where)) or 0)
    column = _SORT_COLUMNS[sort]
    ordered = column.desc() if order == "desc" else column.asc()
    rows = db.scalars(
        sa.select(R)
        .where(*where)
        .order_by(sa.nulls_last(ordered), R.id.desc() if order == "desc" else R.id.asc())
        .limit(limit)
        .offset(offset)
    ).all()
    summaries = _summaries(db, scope.org_id, rows, keys_visible, spend_visible)
    return RequestList(
        window=InsightsWindow(since=window.since, until=window.until, basis="request_started_at"),
        data=summaries,
        limit=limit,
        offset=offset,
        total=total,
        sort=sort,
        order=order,
        keys_visible=keys_visible,
        spend_visible=spend_visible,
    )


@dataclass(slots=True)
class _AttemptTally:
    sent: int = 0
    retries: int = 0
    fallbacks: int = 0
    skipped: int = 0
    last_provider: str | None = None
    last_ordinal: int = -1


def _summaries(
    db: Session,
    org_id: UUID,
    rows: Any,
    keys_visible: bool,
    spend_visible: bool,
) -> list[RequestSummary]:
    requests = list(rows)
    if not requests:
        return []
    ids = [row.id for row in requests]
    tallies: dict[UUID, _AttemptTally] = defaultdict(_AttemptTally)
    for request_id, ordinal, kind, outcome, provider in db.execute(
        sa.select(A.request_id, A.ordinal, A.kind, A.outcome, A.provider).where(
            A.request_id.in_(ids)
        )
    ):
        tally = tallies[request_id]
        if outcome == "skipped":
            tally.skipped += 1
            continue
        tally.sent += 1
        tally.retries += kind == "retry"
        tally.fallbacks += kind == "fallback"
        if ordinal > tally.last_ordinal:
            tally.last_ordinal, tally.last_provider = ordinal, provider
    recorded = set(db.scalars(sa.select(RoutingDecision.id).where(RoutingDecision.id.in_(ids))))
    projects = project_names(db, org_id, (row.project_id for row in requests))
    deployments = deployment_names(db, org_id, (row.served_deployment_id for row in requests))
    policies = policy_versions(db, org_id, (row.policy_version_id for row in requests))
    keys = key_names(db, org_id, (row.key_id for row in requests)) if keys_visible else {}
    return [
        _summary(
            row,
            tallies[row.id],
            row.id in recorded,
            projects=projects,
            deployments=deployments,
            policies=policies,
            keys=keys,
            keys_visible=keys_visible,
            spend_visible=spend_visible,
        )
        for row in requests
    ]


def _summary(
    row: InferenceRequest,
    tally: _AttemptTally,
    decision_recorded: bool,
    *,
    projects: dict[UUID, str],
    deployments: Any,
    policies: Any,
    keys: Any,
    keys_visible: bool,
    spend_visible: bool,
) -> RequestSummary:
    return RequestSummary(
        request_id=row.request_id,
        route_id=f"rt_{row.id.hex}",
        project=project_ref(projects, row.project_id),
        key=key_ref(keys, row.key_id) if keys_visible else None,
        started_at=utc(row.started_at),
        ended_at=None if row.ended_at is None else utc(row.ended_at),
        duration_ms=row.duration_ms,
        task_class=row.task_class,
        requested_model=row.requested_model,
        streamed=row.streamed,
        origin=row.origin,
        canary=None
        if row.canary_id is None
        else CanaryRef.model_validate({"id": row.canary_id, "arm": row.canary_arm}),
        status=row.status,
        error_code=row.error_code,
        served_alias=row.served_alias,
        served_deployment=deployment_ref(deployments, row.served_deployment_id),
        served_provider=tally.last_provider if row.status == "succeeded" else None,
        policy=policy_ref(policies, row.policy_version_id),
        attempts_sent=tally.sent,
        retries=tally.retries,
        fallbacks=tally.fallbacks,
        skipped=tally.skipped,
        cost_usd=(
            money(Decimal(row.cost_usd)) if spend_visible and row.cost_usd is not None else None
        ),
        cost_uncertain=row.cost_uncertain if spend_visible else False,
        decision_recorded=decision_recorded,
    )


# --- one request ------------------------------------------------------------------------------


def find_request(db: Session, auth: AuthContext, request_id: str) -> tuple[InferenceRequest, Scope]:
    """The request and the caller's standing in its organization, or 404 / 403."""
    row = db.scalar(sa.select(R).where(R.request_id == request_id))
    if row is None:
        raise not_found("request")
    try:
        role = authorize_org(db, auth, row.org_id, Permission.TRACES_READ)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:  # say "request", not "organization"
            raise not_found("request") from exc
        raise
    return row, Scope(org_id=row.org_id, project_id=row.project_id, role=role)


def trace(db: Session, row: InferenceRequest, scope: Scope) -> RequestTrace:
    keys_visible = scope.may(Permission.KEYS_READ)
    spend_visible = scope.may(Permission.SPEND_READ)
    attempts = _attempts(db, row, spend_visible)
    view = decision_view(db, row)
    reservations: list[ReservationOut] = []
    if spend_visible:
        reservations = [
            ReservationOut(
                attempt_ordinal=hold.attempt_ordinal,
                state=hold.state,
                reserved_usd=money(Decimal(hold.reserved_usd)),
                settled_usd=None if hold.settled_usd is None else money(Decimal(hold.settled_usd)),
                created_at=utc(hold.created_at),
                expires_at=utc(hold.expires_at),
                settled_at=None if hold.settled_at is None else utc(hold.settled_at),
            )
            for hold in db.scalars(
                sa.select(BudgetReservation)
                .where(
                    BudgetReservation.request_id == row.id,
                    BudgetReservation.org_id == row.org_id,
                )
                .order_by(BudgetReservation.attempt_ordinal, BudgetReservation.created_at)
            )
        ]
    tally = _AttemptTally()
    for attempt in attempts:
        if attempt.outcome == "skipped":
            tally.skipped += 1
            continue
        tally.sent += 1
        tally.retries += attempt.kind == "retry"
        tally.fallbacks += attempt.kind == "fallback"
        tally.last_provider = attempt.provider
    summary = _summary(
        row,
        tally,
        view.recorded,
        projects=project_names(db, row.org_id, [row.project_id]),
        deployments=deployment_names(db, row.org_id, [row.served_deployment_id]),
        policies=policy_versions(db, row.org_id, [row.policy_version_id]),
        keys=key_names(db, row.org_id, [row.key_id]) if keys_visible else {},
        keys_visible=keys_visible,
        spend_visible=spend_visible,
    )
    return RequestTrace(
        request=summary,
        attempts=attempts,
        reservations=reservations,
        decision=view.decision,
        shadow=view.shadow,
        keys_visible=keys_visible,
        spend_visible=spend_visible,
    )


def attempts_of(db: Session, row: InferenceRequest, scope: Scope) -> list[AttemptOut]:
    return _attempts(db, row, scope.may(Permission.SPEND_READ))


def _attempts(db: Session, row: InferenceRequest, spend_visible: bool) -> list[AttemptOut]:
    attempts = db.scalars(
        sa.select(A).where(A.request_id == row.id, A.org_id == row.org_id).order_by(A.ordinal)
    ).all()
    ids = [attempt.id for attempt in attempts]
    usages = {
        usage.attempt_id: usage
        for usage in db.scalars(
            sa.select(UsageObservation).where(UsageObservation.attempt_id.in_(ids))
        )
    }
    costs = (
        {
            cost.attempt_id: cost
            for cost in db.scalars(
                sa.select(CostObservation).where(CostObservation.attempt_id.in_(ids))
            )
        }
        if spend_visible and ids
        else {}
    )
    card_ids = {cost.rate_card_id for cost in costs.values() if cost.rate_card_id is not None}
    cards = (
        {
            card.id: card
            for card in db.scalars(
                sa.select(RateCard).where(RateCard.id.in_(card_ids), RateCard.org_id == row.org_id)
            )
        }
        if card_ids
        else {}
    )
    names = deployment_names(db, row.org_id, (attempt.deployment_id for attempt in attempts))
    started = utc(row.started_at)
    out = []
    for attempt in attempts:
        usage = usages.get(attempt.id)
        cost = costs.get(attempt.id)
        attempt_start = utc(attempt.started_at)
        out.append(
            AttemptOut(
                ordinal=attempt.ordinal,
                kind=attempt.kind,
                outcome=attempt.outcome,
                alias=attempt.alias,
                provider=attempt.provider,
                deployment=deployment_ref(names, attempt.deployment_id),
                response_status=attempt.response_status,
                error_type=attempt.error_type,
                usage_status=attempt.usage_status,
                started_at=attempt_start,
                ended_at=None if attempt.ended_at is None else utc(attempt.ended_at),
                offset_ms=max(0, round((attempt_start - started).total_seconds() * 1000)),
                first_byte_ms=attempt.first_byte_ms,
                duration_ms=attempt.duration_ms,
                usage=None
                if usage is None
                else UsageOut(
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    total_tokens=usage.total_tokens,
                    source=usage.source,
                    confidence=usage.confidence,
                ),
                cost=None if cost is None else _cost(cost, cards),
            )
        )
    return out


def _cost(cost: CostObservation, cards: dict[UUID, RateCard]) -> CostOut:
    card = None if cost.rate_card_id is None else cards.get(cost.rate_card_id)
    rate_card = None
    if cost.rate_card_id is not None:
        rate_card = RateCardRef(
            id=cost.rate_card_id,
            input_per_million=None if card is None else money(Decimal(card.input_per_million)),
            output_per_million=None if card is None else money(Decimal(card.output_per_million)),
            source=None if card is None else card.source,
            verified=None if card is None else card.verified,
            valid_from=None if card is None else card.valid_from,
        )
    return CostOut(
        amount_usd=money(Decimal(cost.amount_usd)),
        source=cost.source,
        uncertain=cost.uncertain,
        rate_card=rate_card,
    )


# --- the decision ---------------------------------------------------------------------------


def decision_view(db: Session, row: InferenceRequest) -> DecisionView:
    decision = db.scalar(
        sa.select(RoutingDecision).where(
            RoutingDecision.id == row.id, RoutingDecision.org_id == row.org_id
        )
    )
    shadow = db.scalar(
        sa.select(ShadowDecision).where(
            ShadowDecision.request_id == row.request_id, ShadowDecision.org_id == row.org_id
        )
    )
    version_ids = [
        None if decision is None else decision.policy_version_id,
        None if shadow is None else shadow.shadow_policy_version_id,
    ]
    policies = policy_versions(db, row.org_id, version_ids)
    deployments = deployment_names(
        db,
        row.org_id,
        [
            None if decision is None else decision.selected_deployment_id,
            None if shadow is None else shadow.would_select_deployment_id,
        ],
    )
    return DecisionView(
        request_id=row.request_id,
        recorded=decision is not None,
        decision=None if decision is None else _decision(decision, policies, deployments),
        shadow=None if shadow is None else _shadow(shadow, policies, deployments),
    )


def _candidates(snapshot: dict[str, Any]) -> list[CandidateOut]:
    return [CandidateOut.model_validate(item) for item in snapshot.get("candidates") or []]


def _margin(value: Any) -> MarginOut | None:
    return None if not isinstance(value, dict) else MarginOut.model_validate(value)


def _decision(decision: RoutingDecision, policies: Any, deployments: Any) -> DecisionOut:
    snapshot = decision.candidate_snapshot or {}
    estimates = snapshot.get("estimates") or {}
    tokens = estimates.get("input_tokens")
    budget = snapshot.get("budget_remaining_usd")
    return DecisionOut(
        route_id=f"rt_{decision.id.hex}",
        recorded_at=utc(decision.created_at),
        schema_version=decision.schema_version,
        policy=policy_ref(policies, decision.policy_version_id),
        strategy=decision.strategy,
        task_class=decision.task_class,
        selected_alias=decision.selected_alias,
        selected_deployment=deployment_ref(deployments, decision.selected_deployment_id),
        selection_reason=decision.reason,
        ranking=[str(alias) for alias in snapshot.get("ranking") or []],
        input_tokens=None
        if not isinstance(tokens, dict)
        else TokenEstimateOut.model_validate(tokens),
        candidates=_candidates(snapshot),
        selected_score=snapshot.get("selected_score"),
        margin=_margin(snapshot.get("margin", decision.margin)),
        quality_weight_disabled=bool(snapshot.get("quality_weight_disabled", False)),
        budget_remaining_usd=None if budget is None else str(budget),
        evaluation_ms=money(Decimal(decision.evaluation_ms)),
    )


def _shadow(shadow: ShadowDecision, policies: Any, deployments: Any) -> ShadowDecisionOut:
    snapshot = shadow.candidate_snapshot or {}
    reason = snapshot.get("selection_reason")
    return ShadowDecisionOut(
        recorded_at=utc(shadow.created_at),
        policy=policy_ref(policies, shadow.shadow_policy_version_id),
        would_select_alias=shadow.would_select_alias,
        would_select_deployment=deployment_ref(deployments, shadow.would_select_deployment_id),
        served_alias=shadow.served_alias,
        agrees=shadow.would_select_alias is not None
        and shadow.would_select_alias == shadow.served_alias,
        estimated_cost_usd=(
            None if shadow.estimated_cost_usd is None else money(Decimal(shadow.estimated_cost_usd))
        ),
        predicted_latency_ms=shadow.predicted_latency_ms,
        selection_reason=None if reason is None else str(reason),
        candidates=_candidates(snapshot),
        margin=_margin(snapshot.get("margin")),
    )
