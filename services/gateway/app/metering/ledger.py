"""The durable ledger: requests, attempts, usage, cost, and budget reservations.

Unlike the off-path telemetry (``app/routing/recorder.py``), none of this is best effort
(SPEC.md sections 12 and 14). It is written on the request path, in short
transactions at attempt boundaries, never per streamed token:

1. ``begin``: the request row and its routing decision, in one transaction,
   before anything is sent upstream. A request that is served has its decision.
2. ``reserve``: before each attempt, the attempt's cost upper bound is added to
   every budget of the project for the current period, in one transaction. For a
   hard budget the update is conditional (``spent + reserved + amount <= limit``),
   so PostgreSQL's row lock makes admission atomic: concurrent requests can never
   together reserve more than the limit.
3. ``record_attempt``: the attempt row, its usage and cost, and the settlement of
   its reservation (the hold is released and the real cost charged), in one
   transaction.
4. ``finish``: the request's outcome.

If a gateway dies between 2 and 3, the reservation stays open until it expires;
``expire_reservations`` then charges it in full and marks the charge uncertain.
That is the conservative direction: a budget is never under-counted because a
process crashed.

Budget periods are UTC days and UTC calendar months (SPEC.md section 14.2).
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.metering.tables import (
    budget_accounts,
    budget_periods,
    budget_reservations,
    cost_observations,
    inference_requests,
    upstream_attempts,
    usage_observations,
)
from app.routing.decision_record import ServedDecision, decision_values
from app.routing.tables import routing_decisions

logger = logging.getLogger("tenax.gateway.ledger")

ZERO = Decimal(0)
# Expired reservations are reconciled in batches of this size.
EXPIRY_BATCH = 100


def period_start(period: str, today: date) -> date:
    return today.replace(day=1) if period == "monthly" else today


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class RequestStart:
    """What is known of a request before its first attempt."""

    id: UUID
    request_id: str
    org_id: UUID
    project_id: UUID
    key_id: UUID | None
    policy_version_id: UUID | None
    requested_model: str
    task_class: str
    streamed: bool
    started_at: datetime
    # "api": an application's request. "lab": a call Tenax Lab made (a live benchmark,
    # an evaluation run or the playground). "shadow": an approved live shadow call
    # (ADR 0048). Only the first has a key and a routing decision.
    origin: str = "api"
    # The canary it is part of and the arm that serves it: both or neither (ADR 0047).
    canary_id: UUID | None = None
    canary_arm: str | None = None


class RequestStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REJECTED = "rejected"  # refused before any upstream call (budget, eligibility)
    INTERRUPTED = "interrupted"  # a stream that broke after it began
    CANCELLED = "cancelled"  # the client went away


@dataclass(frozen=True, slots=True)
class RequestEnd:
    status: RequestStatus
    ended_at: datetime
    duration_ms: int
    attempt_count: int = 0
    error_code: str | None = None
    served_alias: str | None = None
    served_deployment_id: UUID | None = None
    cost_usd: Decimal | None = None
    cost_uncertain: bool = False


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    NOT_NEEDED = "not_needed"  # the project has no budget
    DENIED = "denied"  # a hard budget has not enough left


@dataclass(frozen=True, slots=True)
class Reservation:
    status: ReservationStatus
    id: UUID | None = None
    amount_usd: Decimal = ZERO
    allocations: tuple[tuple[UUID, date], ...] = ()


@dataclass(frozen=True, slots=True)
class UsageRecord:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    # provider_reported or gateway_upper_bound
    source: str
    # reported or upper_bound
    confidence: str


@dataclass(frozen=True, slots=True)
class CostRecord:
    amount_usd: Decimal
    # calculated_from_reported_usage or reservation_upper_bound
    source: str
    uncertain: bool
    rate_card_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    id: UUID
    request: RequestStart
    ordinal: int
    kind: str
    outcome: str
    alias: str
    deployment_id: UUID | None
    provider: str
    usage_status: str
    started_at: datetime
    ended_at: datetime | None = None
    response_status: int | None = None
    error_type: str | None = None
    first_byte_ms: int | None = None
    duration_ms: int | None = None
    usage: UsageRecord | None = None
    cost: CostRecord | None = None


@dataclass(frozen=True, slots=True)
class BudgetView:
    """A project's hard budgets as seen at routing time (not the atomic check)."""

    remaining_usd: Decimal | None = None  # the tightest hard budget; None if none
    budgets: tuple[UUID, ...] = field(default=())


class Ledger(Protocol):
    async def begin(
        self, request: RequestStart, decision: ServedDecision | None = None
    ) -> None: ...

    async def reserve(
        self, request: RequestStart, *, ordinal: int, amount_usd: Decimal, expires_at: datetime
    ) -> Reservation: ...

    async def record_attempt(
        self, attempt: AttemptRecord, reservation: Reservation | None
    ) -> None: ...

    async def release(self, reservation: Reservation) -> None: ...

    async def finish(self, request: RequestStart, end: RequestEnd) -> None: ...

    async def expire_reservations(self, now: datetime) -> int: ...


class _Denied(Exception):
    """A hard budget refused the reservation; the transaction is rolled back."""


class SqlLedger:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    def _insert(self) -> Any:
        return postgresql.insert if self._engine.dialect.name == "postgresql" else sqlite.insert

    # --- requests ---------------------------------------------------------------

    async def begin(self, request: RequestStart, decision: ServedDecision | None = None) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.insert(inference_requests).values(
                    id=request.id,
                    request_id=request.request_id,
                    org_id=request.org_id,
                    project_id=request.project_id,
                    key_id=request.key_id,
                    policy_version_id=request.policy_version_id,
                    requested_model=request.requested_model[:100],
                    task_class=request.task_class,
                    streamed=request.streamed,
                    origin=request.origin,
                    canary_id=request.canary_id,
                    canary_arm=request.canary_arm,
                    status=RequestStatus.IN_PROGRESS.value,
                    attempt_count=0,
                    cost_uncertain=False,
                    started_at=request.started_at,
                )
            )
            if decision is not None:
                await connection.execute(
                    sa.insert(routing_decisions).values(**decision_values(decision))
                )

    async def finish(self, request: RequestStart, end: RequestEnd) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.update(inference_requests)
                .where(
                    inference_requests.c.id == request.id,
                    inference_requests.c.project_id == request.project_id,
                )
                .values(
                    status=end.status.value,
                    error_code=end.error_code,
                    attempt_count=end.attempt_count,
                    served_alias=end.served_alias,
                    served_deployment_id=end.served_deployment_id,
                    cost_usd=end.cost_usd,
                    cost_uncertain=end.cost_uncertain,
                    ended_at=end.ended_at,
                    duration_ms=end.duration_ms,
                )
            )

    # --- budgets ----------------------------------------------------------------

    async def reserve(
        self, request: RequestStart, *, ordinal: int, amount_usd: Decimal, expires_at: datetime
    ) -> Reservation:
        now = datetime.now(UTC)
        today = now.date()
        try:
            async with self._engine.begin() as connection:
                budgets = (
                    await connection.execute(
                        sa.select(
                            budget_accounts.c.id,
                            budget_accounts.c.period,
                            budget_accounts.c.limit_usd,
                            budget_accounts.c.limit_mode,
                        )
                        .where(
                            budget_accounts.c.project_id == request.project_id,
                            budget_accounts.c.org_id == request.org_id,
                        )
                        # One lock order for every transaction, so two never deadlock.
                        .order_by(budget_accounts.c.id)
                    )
                ).all()
                if not budgets:
                    return Reservation(ReservationStatus.NOT_NEEDED)

                allocations: list[tuple[UUID, date]] = []
                for budget in budgets:
                    start = period_start(budget.period, today)
                    await self._ensure_period(connection, request, budget.id, start)
                    p = budget_periods
                    statement = (
                        sa.update(p)
                        .where(p.c.budget_id == budget.id, p.c.period_start == start)
                        .values(reserved_usd=p.c.reserved_usd + amount_usd, updated_at=now)
                    )
                    if budget.limit_mode == "hard":
                        statement = statement.where(
                            p.c.spent_usd + p.c.reserved_usd + amount_usd <= budget.limit_usd
                        )
                    result = await connection.execute(statement)
                    if result.rowcount != 1:
                        raise _Denied
                    allocations.append((budget.id, start))

                reservation_id = uuid4()
                await connection.execute(
                    sa.insert(budget_reservations).values(
                        id=reservation_id,
                        org_id=request.org_id,
                        project_id=request.project_id,
                        request_id=request.id,
                        attempt_ordinal=ordinal,
                        reserved_usd=amount_usd,
                        state="reserved",
                        allocations=[
                            {"budget_id": str(budget_id), "period_start": start.isoformat()}
                            for budget_id, start in allocations
                        ],
                        created_at=now,
                        expires_at=expires_at,
                    )
                )
        except _Denied:
            return Reservation(ReservationStatus.DENIED)
        return Reservation(
            ReservationStatus.RESERVED,
            id=reservation_id,
            amount_usd=amount_usd,
            allocations=tuple(allocations),
        )

    async def _ensure_period(
        self, connection: AsyncConnection, request: RequestStart, budget_id: UUID, start: date
    ) -> None:
        """Create the period's counter row if this is the period's first reservation.

        A budget created part-way through a period starts from the cost already
        recorded for the project in that period, so it does not begin at zero.
        """
        spent = (
            sa.select(sa.func.coalesce(sa.func.sum(cost_observations.c.amount_usd), ZERO))
            .where(
                cost_observations.c.project_id == request.project_id,
                cost_observations.c.observed_at >= _day_start(start),
            )
            .scalar_subquery()
        )
        statement = (
            self._insert()(budget_periods)
            .from_select(
                [
                    "budget_id",
                    "period_start",
                    "org_id",
                    "project_id",
                    "spent_usd",
                    "uncertain_usd",
                    "reserved_usd",
                    "updated_at",
                ],
                sa.select(
                    sa.literal(budget_id, sa.Uuid),
                    sa.literal(start, sa.Date),
                    sa.literal(request.org_id, sa.Uuid),
                    sa.literal(request.project_id, sa.Uuid),
                    spent,
                    sa.literal(ZERO, budget_periods.c.uncertain_usd.type),
                    sa.literal(ZERO, budget_periods.c.reserved_usd.type),
                    sa.literal(datetime.now(UTC), sa.DateTime(timezone=True)),
                ),
            )
            .on_conflict_do_nothing(index_elements=["budget_id", "period_start"])
        )
        await connection.execute(statement)

    async def _settle(
        self,
        connection: AsyncConnection,
        reservation_id: UUID,
        *,
        amount_usd: Decimal,
        uncertain_usd: Decimal,
        state: str,
        now: datetime,
    ) -> bool:
        """Close a reservation and move its hold into spend. False if already closed.

        The state change is conditional, so a settlement and an expiry of the
        same reservation can never both be applied.
        """
        r = budget_reservations
        row = (
            await connection.execute(
                sa.update(r)
                .where(r.c.id == reservation_id, r.c.state == "reserved")
                .values(state=state, settled_usd=amount_usd, settled_at=now)
                .returning(r.c.reserved_usd, r.c.allocations)
            )
        ).first()
        if row is None:
            return False
        held = Decimal(row.reserved_usd)
        for allocation in row.allocations or []:
            p = budget_periods
            await connection.execute(
                sa.update(p)
                .where(
                    p.c.budget_id == UUID(allocation["budget_id"]),
                    p.c.period_start == date.fromisoformat(allocation["period_start"]),
                )
                .values(
                    reserved_usd=p.c.reserved_usd - held,
                    spent_usd=p.c.spent_usd + amount_usd,
                    uncertain_usd=p.c.uncertain_usd + uncertain_usd,
                    updated_at=now,
                )
            )
        return True

    # --- attempts ---------------------------------------------------------------

    async def record_attempt(self, attempt: AttemptRecord, reservation: Reservation | None) -> None:
        request = attempt.request
        now = datetime.now(UTC)
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.insert(upstream_attempts).values(
                    id=attempt.id,
                    org_id=request.org_id,
                    project_id=request.project_id,
                    request_id=request.id,
                    ordinal=attempt.ordinal,
                    kind=attempt.kind,
                    outcome=attempt.outcome,
                    alias=attempt.alias,
                    deployment_id=attempt.deployment_id,
                    provider=attempt.provider,
                    response_status=attempt.response_status,
                    error_type=attempt.error_type,
                    usage_status=attempt.usage_status,
                    started_at=attempt.started_at,
                    ended_at=attempt.ended_at,
                    first_byte_ms=attempt.first_byte_ms,
                    duration_ms=attempt.duration_ms,
                )
            )
            if attempt.usage is not None:
                await connection.execute(
                    sa.insert(usage_observations).values(
                        id=uuid4(),
                        org_id=request.org_id,
                        project_id=request.project_id,
                        attempt_id=attempt.id,
                        input_tokens=attempt.usage.input_tokens,
                        output_tokens=attempt.usage.output_tokens,
                        total_tokens=attempt.usage.total_tokens,
                        source=attempt.usage.source,
                        confidence=attempt.usage.confidence,
                        observed_at=now,
                    )
                )
            if attempt.cost is not None:
                await connection.execute(
                    sa.insert(cost_observations).values(
                        id=uuid4(),
                        org_id=request.org_id,
                        project_id=request.project_id,
                        attempt_id=attempt.id,
                        rate_card_id=attempt.cost.rate_card_id,
                        amount_usd=attempt.cost.amount_usd,
                        currency="USD",
                        source=attempt.cost.source,
                        uncertain=attempt.cost.uncertain,
                        observed_at=now,
                    )
                )
            if reservation is not None and reservation.id is not None:
                amount = attempt.cost.amount_usd if attempt.cost is not None else ZERO
                uncertain = amount if attempt.cost is not None and attempt.cost.uncertain else ZERO
                await self._settle(
                    connection,
                    reservation.id,
                    amount_usd=amount,
                    uncertain_usd=uncertain,
                    state="settled",
                    now=now,
                )

    async def release(self, reservation: Reservation) -> None:
        """Give a hold back unused (nothing was sent, or nothing could have been used)."""
        if reservation.id is None:
            return
        now = datetime.now(UTC)
        async with self._engine.begin() as connection:
            await self._settle(
                connection,
                reservation.id,
                amount_usd=ZERO,
                uncertain_usd=ZERO,
                state="settled",
                now=now,
            )

    async def expire_reservations(self, now: datetime) -> int:
        """Charge reservations whose holder never settled them (SPEC.md section 14.2).

        A reservation outlives its request only if the gateway that held it died or
        lost its database mid-request. The attempt may have run, so the full upper
        bound is charged and counted as uncertain. Safe to run on every instance.
        """
        r = budget_reservations
        async with self._engine.connect() as connection:
            rows = (
                await connection.execute(
                    sa.select(r.c.id, r.c.reserved_usd)
                    .where(r.c.state == "reserved", r.c.expires_at < now)
                    .order_by(r.c.expires_at)
                    .limit(EXPIRY_BATCH)
                )
            ).all()
        expired = 0
        for row in rows:
            held = Decimal(row.reserved_usd)
            async with self._engine.begin() as connection:
                if await self._settle(
                    connection,
                    row.id,
                    amount_usd=held,
                    uncertain_usd=held,
                    state="expired",
                    now=now,
                ):
                    expired += 1
        if expired:
            logger.warning(
                "reconciled %d expired budget reservation(s) at their upper bound", expired
            )
        return expired


async def budget_view(
    connection: AsyncConnection, *, org_id: UUID | None, project_id: UUID, today: date
) -> BudgetView:
    """What the project's hard budgets have left this period, for the routing snapshot."""
    rows = (
        await connection.execute(
            sa.select(
                budget_accounts.c.id, budget_accounts.c.period, budget_accounts.c.limit_usd
            ).where(
                budget_accounts.c.project_id == project_id,
                budget_accounts.c.limit_mode == "hard",
                *([budget_accounts.c.org_id == org_id] if org_id is not None else []),
            )
        )
    ).all()
    if not rows:
        return BudgetView()
    keys = [(row.id, period_start(row.period, today)) for row in rows]
    p = budget_periods
    counters = {
        (counter.budget_id, counter.period_start): counter
        for counter in (
            await connection.execute(
                sa.select(p.c.budget_id, p.c.period_start, p.c.spent_usd, p.c.reserved_usd).where(
                    p.c.budget_id.in_([budget_id for budget_id, _ in keys]),
                    p.c.period_start >= min(start for _, start in keys),
                )
            )
        ).all()
    }
    remaining: list[Decimal] = []
    for row, key in zip(rows, keys, strict=True):
        counter = counters.get(key)
        used = (
            ZERO if counter is None else Decimal(counter.spent_usd) + Decimal(counter.reserved_usd)
        )
        remaining.append(max(ZERO, Decimal(row.limit_usd) - used))
    return BudgetView(remaining_usd=min(remaining), budgets=tuple(row.id for row in rows))


def reservation_expiry(now: datetime, *, seconds: float) -> datetime:
    return now + timedelta(seconds=seconds)
