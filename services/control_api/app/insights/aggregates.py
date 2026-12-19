"""Overview, usage and cost, latency and reliability: aggregates over the gateway's ledger.

A request is counted in the window it started in, and everything it did (its
attempts, their usage and cost) is counted with it, so a breakdown always adds up
to its total. Aggregation happens in SQL, filtered by organization first.
"""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.api.v1.budgets import period_status
from app.errors import forbidden
from app.identity.rbac import Permission
from app.insights.common import (
    Bucket,
    Scope,
    Window,
    as_money,
    bucket_start,
    bucket_value,
    deployment_names,
    deployment_ref,
    key_names,
    latency_stat,
    money_of,
    percent,
    percentiles,
    project_names,
    project_ref,
    request_filters,
)
from app.insights.schemas import (
    REQUEST_STATUSES,
    AttemptCounts,
    CodeCount,
    DecisionCoverage,
    DeploymentReliability,
    InsightsAlert,
    InsightsWindow,
    LatencyPoint,
    LatencyReport,
    OverviewLatency,
    OverviewOut,
    RequestCounts,
    RequestOutcome,
    ServedBy,
    SpendTotals,
    TokenTotals,
    UsageGroup,
    UsageGrouping,
    UsageReport,
    UsageTotals,
)
from app.models import (
    BudgetAccount,
    BudgetReservation,
    CostObservation,
    InferenceRequest,
    RoutingDecision,
    UpstreamAttempt,
    UsageObservation,
)

R, A = InferenceRequest, UpstreamAttempt
C, U = CostObservation, UsageObservation

# An application request's decision is written with its record (ADR 0034); before that it
# was written off the response path, shortly after. Coverage only counts requests older
# than this, so one in flight is never "missing".
DECISION_SETTLE_SECONDS = 60
# The gateway finishes a request's record within its deadline (minutes); one still in
# progress after an hour was abandoned, for example by a gateway that stopped.
STUCK_AFTER = timedelta(hours=1)

SENT = A.outcome != "skipped"
FAILED = A.outcome.in_(("failed", "interrupted"))


def _window(window: Window) -> InsightsWindow:
    return InsightsWindow(since=window.since, until=window.until, basis="request_started_at")


def _codes(rows: Any) -> list[CodeCount]:
    counts: dict[str, int] = defaultdict(int)
    for code, count in rows:
        counts[code or "UNSPECIFIED"] += int(count)
    return [
        CodeCount(code=code, count=count)
        for code, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]


# --- spend and tokens -------------------------------------------------------------------------


def _sum_when(condition: sa.ColumnElement[bool], value: Any) -> sa.ColumnElement[Any]:
    return sa.func.coalesce(sa.func.sum(sa.case((condition, value), else_=0)), 0)


def _ledger_columns() -> list[sa.ColumnElement[Any]]:
    """Over sent attempts LEFT JOIN cost and usage: one row's worth of spend and tokens."""
    reported, upper = U.confidence == "reported", U.confidence == "upper_bound"
    return [
        sa.func.count(A.id).label("attempts"),
        _sum_when(C.uncertain.is_(False), C.amount_usd).label("calculated"),
        _sum_when(C.uncertain.is_(True), C.amount_usd).label("upper_bound"),
        sa.func.count(C.id).label("costed"),
        _sum_when(C.uncertain.is_(True), 1).label("uncertain"),
        _sum_when(reported, sa.func.coalesce(U.input_tokens, 0)).label("input_reported"),
        _sum_when(reported, sa.func.coalesce(U.output_tokens, 0)).label("output_reported"),
        _sum_when(reported, 1).label("attempts_reported"),
        _sum_when(upper, sa.func.coalesce(U.input_tokens, 0)).label("input_upper"),
        _sum_when(upper, sa.func.coalesce(U.output_tokens, 0)).label("output_upper"),
        _sum_when(upper, 1).label("attempts_upper"),
        _sum_when(sa.and_(U.id.is_not(None), C.id.is_(None)), 1).label("unpriced"),
    ]


def _ledger_select(scope: Scope, window: Window, *group: sa.ColumnElement[Any]) -> sa.Select[Any]:
    statement = (
        sa.select(*group, *_ledger_columns())
        .select_from(A)
        .join(R, R.id == A.request_id)
        .outerjoin(C, C.attempt_id == A.id)
        .outerjoin(U, U.attempt_id == A.id)
        .where(*request_filters(scope, window), SENT)
    )
    return statement.group_by(*group) if group else statement


@dataclass(frozen=True, slots=True)
class Ledger:
    attempts: int
    spend: SpendTotals
    tokens: TokenTotals
    unpriced: int


ZERO_LEDGER_ROW: dict[str, Any] = {
    "attempts": 0,
    "calculated": 0,
    "upper_bound": 0,
    "costed": 0,
    "uncertain": 0,
    "input_reported": 0,
    "output_reported": 0,
    "attempts_reported": 0,
    "input_upper": 0,
    "output_upper": 0,
    "attempts_upper": 0,
    "unpriced": 0,
}


def _ledger(row: Any) -> Ledger:
    values = row if isinstance(row, dict) else row._mapping
    calculated, upper = as_money(values["calculated"]), as_money(values["upper_bound"])
    return Ledger(
        attempts=int(values["attempts"]),
        spend=SpendTotals(
            total_usd=money_of(calculated + upper),
            calculated_usd=money_of(calculated),
            upper_bound_usd=money_of(upper),
            attempts_costed=int(values["costed"]),
            attempts_uncertain=int(values["uncertain"]),
        ),
        tokens=TokenTotals(
            input_reported=int(values["input_reported"]),
            output_reported=int(values["output_reported"]),
            attempts_reported=int(values["attempts_reported"]),
            input_upper_bound=int(values["input_upper"]),
            output_upper_bound=int(values["output_upper"]),
            attempts_upper_bound=int(values["attempts_upper"]),
        ),
        unpriced=int(values["unpriced"]),
    )


# --- overview ---------------------------------------------------------------------------------


def overview(db: Session, scope: Scope, window: Window, now: datetime) -> OverviewOut:
    where = request_filters(scope, window)

    by_status = dict.fromkeys(REQUEST_STATUSES, 0)
    streamed = 0
    for status, count, streams in db.execute(
        sa.select(R.status, sa.func.count(), sa.func.sum(sa.case((R.streamed, 1), else_=0)))
        .where(*where)
        .group_by(R.status)
    ):
        by_status[status] = int(count)
        streamed += int(streams or 0)
    total = sum(by_status.values())
    requests = RequestCounts(
        total=total,
        by_status=by_status,
        streamed=streamed,
        success_rate_percent=percent(by_status["succeeded"], total - by_status["in_progress"]),
    )

    attempts = _attempt_counts(db, where)
    durations = percentiles(
        db,
        sa.select(R.duration_ms).where(*where, R.status == "succeeded", R.duration_ms.is_not(None)),
    )
    first_bytes = percentiles(
        db,
        sa.select(A.first_byte_ms)
        .join(R, R.id == A.request_id)
        .where(*where, SENT, A.first_byte_ms.is_not(None)),
    )
    latency = OverviewLatency(
        request_duration=latency_stat(durations.get(())),
        upstream_first_byte=latency_stat(first_bytes.get(())),
    )

    ledger: Ledger | None = None
    if scope.may(Permission.SPEND_READ):
        ledger = _ledger(db.execute(_ledger_select(scope, window)).one())

    decisions = _decision_coverage(db, where, now)
    return OverviewOut(
        window=_window(window),
        project_id=scope.project_id,
        generated_at=now,
        requests=requests,
        attempts=attempts,
        latency=latency,
        spend=None if ledger is None else ledger.spend,
        tokens=None if ledger is None else ledger.tokens,
        served_by=_served_by(db, scope, where),
        decisions=decisions,
        alerts=_alerts(db, scope, window, now, attempts, ledger, decisions),
    )


def _attempt_counts(db: Session, where: list[sa.ColumnElement[bool]]) -> AttemptCounts:
    joined = sa.select().select_from(A).join(R, R.id == A.request_id).where(*where)
    sent: dict[str, int] = defaultdict(int)
    skipped = 0
    for kind, outcome, count in db.execute(
        joined.add_columns(A.kind, A.outcome, sa.func.count()).group_by(A.kind, A.outcome)
    ):
        if outcome == "skipped":
            skipped += int(count)
        else:
            sent[kind] += int(count)

    def requests_with(kind: str) -> int:
        return int(
            db.scalar(
                joined.add_columns(sa.func.count(sa.distinct(A.request_id))).where(
                    SENT, A.kind == kind
                )
            )
            or 0
        )

    return AttemptCounts(
        sent=sum(sent.values()),
        initial=sent["initial"],
        retries=sent["retry"],
        fallbacks=sent["fallback"],
        skipped=skipped,
        requests_with_retry=requests_with("retry"),
        requests_with_fallback=requests_with("fallback"),
        skipped_by_reason=_codes(
            db.execute(
                joined.add_columns(A.error_type, sa.func.count())
                .where(A.outcome == "skipped")
                .group_by(A.error_type)
            )
        ),
        failed_by_error=_codes(
            db.execute(
                joined.add_columns(A.error_type, sa.func.count())
                .where(FAILED)
                .group_by(A.error_type)
            )
        ),
    )


def _served_by(db: Session, scope: Scope, where: list[sa.ColumnElement[bool]]) -> list[ServedBy]:
    rows = db.execute(
        sa.select(A.alias, A.provider, A.deployment_id, sa.func.count(sa.distinct(A.request_id)))
        .join(R, R.id == A.request_id)
        .where(*where, A.outcome == "succeeded")
        .group_by(A.alias, A.provider, A.deployment_id)
    ).all()
    names = deployment_names(db, scope.org_id, (row[2] for row in rows))
    served = [
        ServedBy(
            alias=alias,
            provider=provider,
            deployment=deployment_ref(names, deployment_id),
            requests=int(count),
        )
        for alias, provider, deployment_id, count in rows
    ]
    return sorted(served, key=lambda item: (-item.requests, item.alias))


def _decision_coverage(
    db: Session, where: list[sa.ColumnElement[bool]], now: datetime
) -> DecisionCoverage:
    # Application requests only. Tenax Lab's calls have no row in routing_decisions by
    # design (ADR 0034): a Lab run keeps its decisions with the run, and a playground call
    # names its deployment, so it has none.
    settled = [
        *where,
        R.origin == "api",
        R.started_at < now - timedelta(seconds=DECISION_SETTLE_SECONDS),
    ]
    # A request's id is its routing decision's id (the rt_... route id).
    requests, recorded = db.execute(
        sa.select(sa.func.count(R.id), sa.func.count(RoutingDecision.id))
        .select_from(R)
        .outerjoin(RoutingDecision, RoutingDecision.id == R.id)
        .where(*settled)
    ).one()
    return DecisionCoverage(
        requests=int(requests),
        recorded=int(recorded),
        missing=int(requests) - int(recorded),
        settle_seconds=DECISION_SETTLE_SECONDS,
    )


def _alerts(
    db: Session,
    scope: Scope,
    window: Window,
    now: datetime,
    attempts: AttemptCounts,
    ledger: Ledger | None,
    decisions: DecisionCoverage,
) -> list[InsightsAlert]:
    alerts: list[InsightsAlert] = []

    if scope.may(Permission.BUDGETS_READ):
        budgets = db.scalars(
            sa.select(BudgetAccount)
            .where(
                BudgetAccount.org_id == scope.org_id,
                *(
                    [BudgetAccount.project_id == scope.project_id]
                    if scope.project_id is not None
                    else []
                ),
            )
            .order_by(BudgetAccount.project_id, BudgetAccount.period)
        ).all()
        names = project_names(db, scope.org_id, (budget.project_id for budget in budgets))
        for budget in budgets:
            status = period_status(db, budget, now)
            project = project_ref(names, budget.project_id)
            enforced = "requests are refused" if budget.limit_mode == "hard" else "not enforced"
            if status.exhausted:
                alerts.append(
                    InsightsAlert(
                        code="BUDGET_EXHAUSTED",
                        severity="critical" if budget.limit_mode == "hard" else "warning",
                        message=(
                            f"The {budget.period} {budget.limit_mode} budget is used up for "
                            f"the current period ({enforced})."
                        ),
                        project=project,
                    )
                )
            elif status.alert_reached:
                alerts.append(
                    InsightsAlert(
                        code="BUDGET_ALERT",
                        severity="warning",
                        message=(
                            f"The {budget.period} budget has reached its alert threshold: "
                            f"{status.used_percent}% used or held."
                        ),
                        project=project,
                    )
                )

    circuit = sum(
        item.count for item in attempts.skipped_by_reason if item.code.startswith("CIRCUIT_")
    )
    if circuit:
        alerts.append(
            InsightsAlert(
                code="CIRCUIT_OPEN_SKIPS",
                severity="warning",
                message="Targets were skipped because their circuit breaker was open.",
                count=circuit,
            )
        )

    if ledger is not None and ledger.spend.attempts_uncertain:
        alerts.append(
            InsightsAlert(
                code="UNCERTAIN_SPEND",
                severity="info",
                message=(
                    "Some attempts were charged at their upper bound because the provider "
                    "reported no usage; their true cost is at most the amount shown."
                ),
                count=ledger.spend.attempts_uncertain,
            )
        )

    if scope.may(Permission.SPEND_READ):
        expired = int(
            db.scalar(
                sa.select(sa.func.count(BudgetReservation.id))
                .join(R, R.id == BudgetReservation.request_id)
                .where(*request_filters(scope, window), BudgetReservation.state == "expired")
            )
            or 0
        )
        if expired:
            alerts.append(
                InsightsAlert(
                    code="RESERVATIONS_EXPIRED",
                    severity="warning",
                    message=(
                        "Budget reservations expired before their attempt settled. Their "
                        "upper bound was charged to the budget but is not in any attempt's cost."
                    ),
                    count=expired,
                )
            )

    if decisions.missing:
        alerts.append(
            InsightsAlert(
                code="DECISIONS_NOT_RECORDED",
                severity="info",
                message=(
                    "Some application requests have no recorded routing decision. A "
                    "decision is written with its request, so these are older requests "
                    "whose decision was dropped under load, or a fault worth investigating."
                ),
                count=decisions.missing,
            )
        )

    stuck = int(
        db.scalar(
            sa.select(sa.func.count(R.id)).where(
                *request_filters(scope, window),
                R.status == "in_progress",
                R.started_at < now - STUCK_AFTER,
            )
        )
        or 0
    )
    if stuck:
        alerts.append(
            InsightsAlert(
                code="REQUESTS_STUCK",
                severity="warning",
                message=(
                    "Requests started over an hour ago are still recorded as in progress; "
                    "the gateway may have stopped before finishing their record."
                ),
                count=stuck,
            )
        )
    return alerts


# --- usage and cost ---------------------------------------------------------------------------

# Groupings that follow the attempt (where the call went) rather than the request.
ATTEMPT_GROUPS = frozenset({"model", "provider"})


def usage(
    db: Session,
    scope: Scope,
    window: Window,
    group_by: UsageGrouping,
    limit: int,
    offset: int,
) -> UsageReport:
    if group_by == "key" and not scope.may(Permission.KEYS_READ):
        raise forbidden()
    where = request_filters(scope, window)

    group = _group_expression(db, group_by)
    if group_by in ATTEMPT_GROUPS:
        request_rows = db.execute(
            sa.select(group, sa.func.count(sa.distinct(A.request_id)))
            .join(R, R.id == A.request_id)
            .where(*where, SENT)
            .group_by(group)
        )
    else:
        request_rows = db.execute(
            sa.select(group, sa.func.count(R.id)).where(*where).group_by(group)
        )
    request_counts: dict[str, int] = {}
    # The value each group was read as, to look its name up.
    raw_keys: dict[str, Any] = {}
    for raw, count in request_rows:
        key = _group_key(group_by, raw)
        request_counts[key] = int(count)
        raw_keys[key] = raw

    ledgers: dict[str, Ledger] = {}
    for row in db.execute(_ledger_select(scope, window, group.label("g"))):
        key = _group_key(group_by, row.g)
        ledgers[key] = _ledger(row)
        raw_keys.setdefault(key, row.g)

    keys = set(request_counts) | set(ledgers)
    if group_by == "day":
        keys |= {moment.date().isoformat() for moment in window.buckets("day")}
    labeler = _labeler(db, scope, group_by, raw_keys)
    empty = _ledger(ZERO_LEDGER_ROW)
    groups = []
    for key in keys:
        found = ledgers.get(key, empty)
        label, detail = labeler(key)
        groups.append(
            UsageGroup(
                key=key,
                label=label,
                detail=detail,
                requests=request_counts.get(key, 0),
                attempts=found.attempts,
                spend=found.spend,
                tokens=found.tokens,
                unpriced_attempts=found.unpriced,
            )
        )
    if group_by == "day":
        groups.sort(key=lambda item: item.key)
    else:
        groups.sort(
            key=lambda item: (
                -as_money(item.spend.total_usd),
                -item.requests,
                -item.attempts,
                item.label,
            )
        )

    totals = _ledger(db.execute(_ledger_select(scope, window)).one())
    total_requests = int(db.scalar(sa.select(sa.func.count(R.id)).where(*where)) or 0)
    return UsageReport(
        window=_window(window),
        project_id=scope.project_id,
        group_by=group_by,
        data=groups[offset : offset + limit],
        limit=limit,
        offset=offset,
        total=len(groups),
        totals=UsageTotals(
            requests=total_requests,
            attempts=totals.attempts,
            spend=totals.spend,
            tokens=totals.tokens,
            unpriced_attempts=totals.unpriced,
        ),
    )


def _group_expression(db: Session, group_by: UsageGrouping) -> Any:
    if group_by == "project":
        return R.project_id
    if group_by == "task_class":
        return R.task_class
    if group_by == "key":
        return R.key_id
    if group_by == "day":
        return bucket_start(db, R.started_at, "day")
    if group_by == "model":
        return A.deployment_id
    return A.provider


NONE_KEY = "none"


def _group_key(group_by: UsageGrouping, raw: Any) -> str:
    if raw is None:
        return NONE_KEY
    if group_by == "day":
        return bucket_value(raw).date().isoformat()
    return str(raw)


def _labeler(
    db: Session, scope: Scope, group_by: UsageGrouping, raw_keys: dict[str, Any]
) -> Callable[[str], tuple[str, str | None]]:
    ids = [raw for raw in raw_keys.values() if isinstance(raw, UUID)]
    if group_by == "project":
        projects = project_names(db, scope.org_id, ids)

        def project_label(key: str) -> tuple[str, str | None]:
            name = projects.get(UUID(key))
            return (name, None) if name is not None else ("Deleted project", key)

        return project_label
    if group_by == "key":
        keys = key_names(db, scope.org_id, ids)

        def key_label(key: str) -> tuple[str, str | None]:
            if key == NONE_KEY:
                return "No key recorded", None
            found = keys.get(UUID(key))
            return (found.name, found.prefix) if found is not None else ("Deleted key", key)

        return key_label
    if group_by == "model":
        deployments = deployment_names(db, scope.org_id, ids)

        def model_label(key: str) -> tuple[str, str | None]:
            if key == NONE_KEY:
                return "No deployment recorded", None
            found = deployments.get(UUID(key))
            if found is None:
                return "Deleted deployment", key
            return found.name, found.model_id

        return model_label
    return lambda key: (key, None)


# --- latency and reliability ------------------------------------------------------------------


def latency(db: Session, scope: Scope, window: Window, bucket: Bucket) -> LatencyReport:
    where = request_filters(scope, window)
    start = bucket_start(db, R.started_at, bucket)

    statuses: dict[datetime, dict[str, int]] = defaultdict(
        lambda: dict.fromkeys(REQUEST_STATUSES, 0)
    )
    for raw, status, count in db.execute(
        sa.select(start, R.status, sa.func.count()).where(*where).group_by(start, R.status)
    ):
        statuses[bucket_value(raw)][status] = int(count)
    fallbacks = {
        bucket_value(raw): int(count)
        for raw, count in db.execute(
            sa.select(start, sa.func.count(sa.distinct(A.request_id)))
            .select_from(A)
            .join(R, R.id == A.request_id)
            .where(*where, SENT, A.kind == "fallback")
            .group_by(start)
        )
    }
    durations = {
        bucket_value(key[0]): found
        for key, found in percentiles(
            db,
            sa.select(start.label("k"), R.duration_ms).where(
                *where, R.status == "succeeded", R.duration_ms.is_not(None)
            ),
        ).items()
    }
    first_bytes = {
        bucket_value(key[0]): found
        for key, found in percentiles(
            db,
            sa.select(start.label("k"), A.first_byte_ms)
            .select_from(A)
            .join(R, R.id == A.request_id)
            .where(*where, SENT, A.first_byte_ms.is_not(None)),
        ).items()
    }
    series = []
    for moment in window.buckets(bucket):
        counts = statuses.get(moment, dict.fromkeys(REQUEST_STATUSES, 0))
        series.append(
            LatencyPoint(
                bucket_start=moment,
                requests=sum(counts.values()),
                by_status=counts,
                with_fallback=fallbacks.get(moment, 0),
                request_duration=latency_stat(durations.get(moment)),
                upstream_first_byte=latency_stat(first_bytes.get(moment)),
            )
        )

    outcomes = [
        RequestOutcome(status=status, error_code=code, count=int(count))
        for status, code, count in db.execute(
            sa.select(R.status, R.error_code, sa.func.count())
            .where(*where, R.status.not_in(("succeeded", "in_progress")))
            .group_by(R.status, R.error_code)
        )
    ]
    outcomes.sort(key=lambda item: (-item.count, item.status, item.error_code or ""))
    return LatencyReport(
        window=_window(window),
        project_id=scope.project_id,
        bucket=bucket,
        series=series,
        deployments=_reliability(db, scope, where),
        request_outcomes=outcomes,
    )


def _reliability(
    db: Session, scope: Scope, where: list[sa.ColumnElement[bool]]
) -> list[DeploymentReliability]:
    target = (A.alias, A.provider, A.deployment_id)
    joined = sa.select().select_from(A).join(R, R.id == A.request_id).where(*where)

    outcomes: dict[tuple[Any, ...], dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for alias, provider, deployment_id, outcome, count in db.execute(
        joined.add_columns(*target, A.outcome, sa.func.count()).group_by(*target, A.outcome)
    ):
        outcomes[(alias, provider, deployment_id)][outcome] = int(count)

    def codes(condition: sa.ColumnElement[bool]) -> dict[tuple[Any, ...], list[CodeCount]]:
        grouped: dict[tuple[Any, ...], list[tuple[str | None, int]]] = defaultdict(list)
        for alias, provider, deployment_id, code, count in db.execute(
            joined.add_columns(*target, A.error_type, sa.func.count())
            .where(condition)
            .group_by(*target, A.error_type)
        ):
            grouped[(alias, provider, deployment_id)].append((code, int(count)))
        return {key: _codes(rows) for key, rows in grouped.items()}

    errors, skips = codes(FAILED), codes(A.outcome == "skipped")
    first_bytes = percentiles(
        db,
        joined.add_columns(*target, A.first_byte_ms).where(SENT, A.first_byte_ms.is_not(None)),
    )
    durations = percentiles(
        db,
        joined.add_columns(*target, A.duration_ms).where(
            A.outcome == "succeeded", A.duration_ms.is_not(None)
        ),
    )
    names = deployment_names(db, scope.org_id, (key[2] for key in outcomes))
    rows = []
    for key, counts in outcomes.items():
        alias, provider, deployment_id = key
        sent = sum(count for outcome, count in counts.items() if outcome != "skipped")
        rows.append(
            DeploymentReliability(
                alias=alias,
                provider=provider,
                deployment=deployment_ref(names, deployment_id),
                sent=sent,
                succeeded=counts["succeeded"],
                failed=counts["failed"],
                interrupted=counts["interrupted"],
                cancelled=counts["cancelled"],
                skipped=counts["skipped"],
                success_rate_percent=percent(counts["succeeded"], sent),
                errors=errors.get(key, []),
                skips=skips.get(key, []),
                first_byte=latency_stat(first_bytes.get(key)),
                duration=latency_stat(durations.get(key)),
            )
        )
    rows.sort(key=lambda item: (-item.sent, -item.skipped, item.alias))
    return rows
