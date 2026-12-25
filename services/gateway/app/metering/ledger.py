"""The durable ledger: requests, attempts, usage, cost, and budget reservations.

Unlike the off-path telemetry (``app/routing/recorder.py``), none of this is best effort
(SPEC.md sections 12 and 14). It is written on the request path, in short
transactions at attempt boundaries, never per streamed token:

1. ``begin``: the request row and its routing decision, together, before anything
   is sent upstream. A request that is served has its decision.
2. ``reserve``: before each attempt, the attempt's cost upper bound is added to
   every budget of the project for the current period, all or none. For a hard budget
   the update is conditional (``spent + reserved + amount <= limit``), so PostgreSQL's
   row lock makes admission atomic: concurrent requests can never together reserve more
   than the limit.
3. ``record_attempt``: the attempt row, its usage and cost, and the settlement of
   its reservation (the hold is released and the real cost charged), together.
4. ``finish``: the request's outcome, together with the record of the attempt that
   ended it (as ``record_attempt``), so a request that is served is recorded in one
   write (ADR 0045).

Rows written together are one statement that commits by itself (``app/writes.py``), and so
are a hold and a settlement (``app/metering/budgets.py``). What one statement cannot do
(open a period's counter, tell why nothing was held) is done in a transaction.

If a gateway dies before an attempt is recorded, the reservation stays open until it expires;
``expire_reservations`` then charges it in full and marks the charge uncertain.
That is the conservative direction: a budget is never under-counted because a
process crashed.

Budget periods are UTC days and UTC calendar months (SPEC.md section 14.2).
"""

import functools
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.metering import budgets
from app.metering.budgets import bind
from app.metering.tables import (
    budget_periods,
    budget_reservations,
    cost_observations,
    inference_requests,
    upstream_attempts,
    usage_observations,
)
from app.routing.decision_record import ServedDecision, decision_values
from app.routing.tables import routing_decisions
from app.writes import Write, Writer, insert_row, write_within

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
class LastAttempt:
    """The attempt that ended a request, to be recorded with the request's outcome."""

    record: AttemptRecord
    reservation: Reservation | None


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

    async def finish(
        self, request: RequestStart, end: RequestEnd, last: LastAttempt | None = None
    ) -> None: ...

    async def expire_reservations(self, now: datetime) -> int: ...


class _Denied(Exception):
    """A hard budget refused the reservation; the transaction is rolled back."""


class SqlLedger:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._writer = Writer(engine)
        # One statement outside a transaction commits by itself. Shares the engine's pool.
        self._single = engine.execution_options(isolation_level="AUTOCOMMIT")
        self._postgresql = engine.dialect.name == "postgresql"

    def _insert(self) -> Any:
        return postgresql.insert if self._postgresql else sqlite.insert

    # --- requests ---------------------------------------------------------------

    async def begin(self, request: RequestStart, decision: ServedDecision | None = None) -> None:
        opened = insert_row(
            inference_requests,
            {
                "id": request.id,
                "request_id": request.request_id,
                "org_id": request.org_id,
                "project_id": request.project_id,
                "key_id": request.key_id,
                "policy_version_id": request.policy_version_id,
                "requested_model": request.requested_model[:100],
                "task_class": request.task_class,
                "streamed": request.streamed,
                "origin": request.origin,
                "canary_id": request.canary_id,
                "canary_arm": request.canary_arm,
                "status": RequestStatus.IN_PROGRESS.value,
                "attempt_count": 0,
                "cost_uncertain": False,
                "started_at": request.started_at,
            },
        )
        if decision is None:
            await self._writer.commit(opened)
        else:
            await self._writer.commit(
                opened, insert_row(routing_decisions, decision_values(decision))
            )

    async def finish(
        self, request: RequestStart, end: RequestEnd, last: LastAttempt | None = None
    ) -> None:
        now = datetime.now(UTC)
        attempt = [] if last is None else _attempt_rows(last.record, now)
        await self._write_and_settle([*attempt, _close_request(request, end)], last, now)

    # --- budgets ----------------------------------------------------------------

    async def reserve(
        self, request: RequestStart, *, ordinal: int, amount_usd: Decimal, expires_at: datetime
    ) -> Reservation:
        now = datetime.now(UTC)
        today = now.date()
        if self._postgresql:
            held = await self._hold_all(request, ordinal, amount_usd, expires_at, now)
            if held is not None:
                return held
        try:
            async with self._engine.begin() as connection:
                accounts = (
                    await connection.execute(
                        budgets.project_budgets(),
                        {"project_id": request.project_id, "org_id": request.org_id},
                    )
                ).all()
                if not accounts:
                    return Reservation(ReservationStatus.NOT_NEEDED)

                allocations: list[tuple[UUID, date]] = []
                for budget in accounts:
                    start = period_start(budget.period, today)
                    hold = {
                        "held_budget_id": budget.id,
                        "held_period": start,
                        "held_usd": amount_usd,
                        # A soft budget is charged whatever it has left.
                        "held_limit": budget.limit_usd if budget.limit_mode == "hard" else None,
                        "held_at": now,
                    }
                    changed = await connection.execute(budgets.hold(), hold)
                    if changed.rowcount != 1:
                        # Either there is no room, or this is the period's first
                        # reservation and there was no counter to hold it on. Tried again
                        # whichever it was: another request may have just opened it.
                        await self._open_period(connection, request, budget.id, start)
                        changed = await connection.execute(budgets.hold(), hold)
                    if changed.rowcount != 1:
                        raise _Denied
                    allocations.append((budget.id, start))

                reservation_id = uuid4()
                await write_within(
                    connection,
                    insert_row(
                        budget_reservations,
                        {
                            "id": reservation_id,
                            "org_id": request.org_id,
                            "project_id": request.project_id,
                            "request_id": request.id,
                            "attempt_ordinal": ordinal,
                            "reserved_usd": amount_usd,
                            "state": "reserved",
                            "allocations": [
                                {"budget_id": str(budget_id), "period_start": start.isoformat()}
                                for budget_id, start in allocations
                            ],
                            "created_at": now,
                            "expires_at": expires_at,
                        },
                    ),
                )
        except _Denied:
            return Reservation(ReservationStatus.DENIED)
        return Reservation(
            ReservationStatus.RESERVED,
            id=reservation_id,
            amount_usd=amount_usd,
            allocations=tuple(allocations),
        )

    async def _hold_all(
        self,
        request: RequestStart,
        ordinal: int,
        amount_usd: Decimal,
        expires_at: datetime,
        now: datetime,
    ) -> Reservation | None:
        """The whole reservation in one statement, for the ordinary case (PostgreSQL).

        None when it held nothing: there is no budget, this is a period's first
        reservation, or a hard budget has no room. Which one it was is for the caller's
        transaction to find out.
        """
        reservation_id = uuid4()
        async with self._single.connect() as connection:
            allocations = (
                await connection.execute(
                    budgets.hold_all(),
                    {
                        "held_project_id": request.project_id,
                        "held_org_id": request.org_id,
                        "held_day": period_start("daily", now.date()),
                        "held_month": period_start("monthly", now.date()),
                        "held_usd": amount_usd,
                        "held_at": now,
                        "held_id": reservation_id,
                        "held_request_id": request.id,
                        "held_attempt_ordinal": ordinal,
                        "held_expires_at": expires_at,
                    },
                )
            ).scalar_one_or_none()
        if allocations is None:
            return None
        return Reservation(
            ReservationStatus.RESERVED,
            id=reservation_id,
            amount_usd=amount_usd,
            allocations=tuple(_allocation(each) for each in allocations),
        )

    async def _open_period(
        self, connection: AsyncConnection, request: RequestStart, budget_id: UUID, start: date
    ) -> None:
        """Create the period's counter row, unless it exists.

        A budget created part-way through a period starts from the cost already
        recorded for the project in that period, so it does not begin at zero. That sum
        reads every cost the project has in the period, so it is made for a period's
        first reservation only, never for each one.
        """
        exists = await connection.execute(
            sa.select(budget_periods.c.budget_id).where(
                budget_periods.c.budget_id == budget_id, budget_periods.c.period_start == start
            )
        )
        if exists.first() is not None:
            return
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
            # Another request may be opening it too; whoever is second uses the first's.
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
        row = (
            await connection.execute(
                budgets.close_reservation(),
                {
                    "settled_id": reservation_id,
                    "settled_state": state,
                    "settled_amount": amount_usd,
                    "settled_time": now,
                },
            )
        ).first()
        if row is None:
            return False
        held = Decimal(row.reserved_usd)
        for budget_id, start in map(_allocation, row.allocations or []):
            await connection.execute(
                budgets.charge(),
                {
                    "charged_budget_id": budget_id,
                    "charged_period": start,
                    "charged_held": held,
                    "charged_spent": amount_usd,
                    "charged_uncertain": uncertain_usd,
                    "charged_at": now,
                },
            )
        return True

    # --- attempts ---------------------------------------------------------------

    async def record_attempt(self, attempt: AttemptRecord, reservation: Reservation | None) -> None:
        now = datetime.now(UTC)
        await self._write_and_settle(
            _attempt_rows(attempt, now), LastAttempt(attempt, reservation), now
        )

    async def _write_and_settle(
        self, writes: Sequence[Write], attempt: LastAttempt | None, now: datetime
    ) -> None:
        """Commit these rows and, if the attempt held a reservation, its settlement."""
        if attempt is None or attempt.reservation is None or attempt.reservation.id is None:
            await self._writer.commit(*writes)
            return
        cost = attempt.record.cost
        amount = cost.amount_usd if cost is not None else ZERO
        uncertain = amount if cost is not None and cost.uncertain else ZERO
        if self._postgresql:
            settlement = Write(
                budgets.settlement(),
                {
                    "settled_id": attempt.reservation.id,
                    "settled_state": "settled",
                    "settled_amount": amount,
                    "settled_uncertain": uncertain,
                    "settled_time": now,
                },
            )
            await self._writer.commit(settlement, *writes)
            return
        async with self._engine.begin() as connection:
            await write_within(connection, *writes)
            await self._settle(
                connection,
                attempt.reservation.id,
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


def _allocation(stored: dict[str, str]) -> tuple[UUID, date]:
    """Where part of a hold is: a budget and its period, as the reservation records it."""
    return UUID(stored["budget_id"]), date.fromisoformat(stored["period_start"])


def _attempt_rows(attempt: AttemptRecord, now: datetime) -> list[Write]:
    """An attempt, with its usage and its cost when it has them."""
    request = attempt.request
    owner = {"org_id": request.org_id, "project_id": request.project_id}
    rows = [
        insert_row(
            upstream_attempts,
            {
                "id": attempt.id,
                **owner,
                "request_id": request.id,
                "ordinal": attempt.ordinal,
                "kind": attempt.kind,
                "outcome": attempt.outcome,
                "alias": attempt.alias,
                "deployment_id": attempt.deployment_id,
                "provider": attempt.provider,
                "response_status": attempt.response_status,
                "error_type": attempt.error_type,
                "usage_status": attempt.usage_status,
                "started_at": attempt.started_at,
                "ended_at": attempt.ended_at,
                "first_byte_ms": attempt.first_byte_ms,
                "duration_ms": attempt.duration_ms,
            },
        )
    ]
    if attempt.usage is not None:
        rows.append(
            insert_row(
                usage_observations,
                {
                    "id": uuid4(),
                    **owner,
                    "attempt_id": attempt.id,
                    "input_tokens": attempt.usage.input_tokens,
                    "output_tokens": attempt.usage.output_tokens,
                    "total_tokens": attempt.usage.total_tokens,
                    "source": attempt.usage.source,
                    "confidence": attempt.usage.confidence,
                    "observed_at": now,
                },
            )
        )
    if attempt.cost is not None:
        rows.append(
            insert_row(
                cost_observations,
                {
                    "id": uuid4(),
                    **owner,
                    "attempt_id": attempt.id,
                    "rate_card_id": attempt.cost.rate_card_id,
                    "amount_usd": attempt.cost.amount_usd,
                    "currency": "USD",
                    "source": attempt.cost.source,
                    "uncertain": attempt.cost.uncertain,
                    "observed_at": now,
                },
            )
        )
    return rows


def _close_request(request: RequestStart, end: RequestEnd) -> Write:
    return Write(
        _close_statement(),
        {
            "closed_id": request.id,
            "closed_project_id": request.project_id,
            "closed_status": end.status.value,
            "closed_error_code": end.error_code,
            "closed_attempt_count": end.attempt_count,
            "closed_served_alias": end.served_alias,
            "closed_served_deployment_id": end.served_deployment_id,
            "closed_cost_usd": end.cost_usd,
            "closed_cost_uncertain": end.cost_uncertain,
            "closed_ended_at": end.ended_at,
            "closed_duration_ms": end.duration_ms,
        },
    )


@functools.cache
def _close_statement() -> sa.Update:
    r = inference_requests
    outcome = (
        r.c.status,
        r.c.error_code,
        r.c.attempt_count,
        r.c.served_alias,
        r.c.served_deployment_id,
        r.c.cost_usd,
        r.c.cost_uncertain,
        r.c.ended_at,
        r.c.duration_ms,
    )
    return (
        sa.update(r)
        .where(
            r.c.id == bind("closed_id", r.c.id),
            r.c.project_id == bind("closed_project_id", r.c.project_id),
        )
        .values({column.name: bind(f"closed_{column.name}", column) for column in outcome})
    )


def reservation_expiry(now: datetime, *, seconds: float) -> datetime:
    return now + timedelta(seconds=seconds)
