"""The durable ledger on a real SQL database (SQLite here; PostgreSQL in the smoke test)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth.tables import metadata
from app.metering.ledger import (
    AttemptRecord,
    CostRecord,
    RequestEnd,
    RequestStart,
    RequestStatus,
    ReservationStatus,
    SqlLedger,
    UsageRecord,
    budget_view,
    period_start,
)
from app.metering.tables import (
    budget_accounts,
    budget_periods,
    budget_reservations,
    cost_observations,
    inference_requests,
    upstream_attempts,
    usage_observations,
)
from app.routing.decision_record import ServedDecision
from app.routing.tables import routing_decisions

pytestmark = pytest.mark.anyio

ORG = uuid.UUID(int=1)
PROJECT = uuid.UUID(int=2)
LATER = datetime.now(UTC) + timedelta(minutes=5)


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'ledger.sqlite').as_posix()}")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    yield created
    await created.dispose()


@pytest.fixture
def ledger(engine: AsyncEngine) -> SqlLedger:
    return SqlLedger(engine)


def start(**overrides: object) -> RequestStart:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "request_id": f"req_{uuid.uuid4().hex}",
        "org_id": ORG,
        "project_id": PROJECT,
        "key_id": uuid.UUID(int=3),
        "policy_version_id": uuid.UUID(int=4),
        "requested_model": "tenax/auto",
        "task_class": "general",
        "streamed": False,
        "started_at": datetime.now(UTC),
    }
    values.update(overrides)
    return RequestStart(**values)  # type: ignore[arg-type]


async def add_budget(
    engine: AsyncEngine, limit: str, *, period: str = "daily", mode: str = "hard"
) -> uuid.UUID:
    budget_id = uuid.uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(budget_accounts).values(
                id=budget_id,
                org_id=ORG,
                project_id=PROJECT,
                period=period,
                limit_usd=Decimal(limit),
                currency="USD",
                limit_mode=mode,
            )
        )
    return budget_id


async def counters(engine: AsyncEngine, budget_id: uuid.UUID) -> tuple[Decimal, Decimal, Decimal]:
    async with engine.connect() as connection:
        row = (
            await connection.execute(
                sa.select(
                    budget_periods.c.spent_usd,
                    budget_periods.c.reserved_usd,
                    budget_periods.c.uncertain_usd,
                ).where(budget_periods.c.budget_id == budget_id)
            )
        ).one()
    return (
        Decimal(str(row.spent_usd)),
        Decimal(str(row.reserved_usd)),
        Decimal(str(row.uncertain_usd)),
    )


def attempt(
    request: RequestStart, *, ordinal: int = 1, cost: CostRecord | None = None
) -> AttemptRecord:
    return AttemptRecord(
        id=uuid.uuid4(),
        request=request,
        ordinal=ordinal,
        kind="initial",
        outcome="succeeded",
        alias="mock-ok",
        deployment_id=uuid.UUID(int=9),
        provider="mock",
        usage_status="reported",
        started_at=datetime.now(UTC),
        ended_at=datetime.now(UTC),
        response_status=200,
        first_byte_ms=12,
        duration_ms=30,
        usage=UsageRecord(3, 4, 7, "provider_reported", "reported"),
        cost=cost,
    )


async def test_a_request_is_opened_attempted_and_closed(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    request = start()
    await ledger.begin(request)
    record = attempt(
        request,
        cost=CostRecord(Decimal("0.00000190"), "calculated_from_reported_usage", False),
    )
    await ledger.record_attempt(record, None)
    await ledger.finish(
        request,
        RequestEnd(
            status=RequestStatus.SUCCEEDED,
            ended_at=datetime.now(UTC),
            duration_ms=40,
            attempt_count=1,
            served_alias="mock-ok",
            cost_usd=Decimal("0.00000190"),
        ),
    )

    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(inference_requests))).one()
        attempt_row = (await connection.execute(sa.select(upstream_attempts))).one()
        usage = (await connection.execute(sa.select(usage_observations))).one()
        cost = (await connection.execute(sa.select(cost_observations))).one()
    assert (row.status, row.attempt_count, row.served_alias) == ("succeeded", 1, "mock-ok")
    assert row.request_id == request.request_id
    assert row.origin == "api"
    assert (attempt_row.request_id, attempt_row.ordinal, attempt_row.outcome) == (
        request.id,
        1,
        "succeeded",
    )
    assert (usage.attempt_id, usage.total_tokens, usage.source) == (
        record.id,
        7,
        "provider_reported",
    )
    assert cost.attempt_id == record.id
    assert cost.source == "calculated_from_reported_usage"


async def test_a_lab_request_is_recorded_as_such_with_no_key(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    await ledger.begin(
        start(origin="lab", key_id=None, policy_version_id=None, requested_model="lab/benchmark")
    )

    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(inference_requests))).one()
    assert (row.origin, row.key_id, row.requested_model) == ("lab", None, "lab/benchmark")


async def test_a_canary_request_keeps_its_canary_and_arm(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    canary = uuid.uuid4()
    await ledger.begin(start(canary_id=canary, canary_arm="candidate"))

    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(inference_requests))).one()
    assert (row.origin, row.canary_id, row.canary_arm) == ("api", canary, "candidate")


# --- the routing decision, written with its request (ADR 0034) -------------------------------

FAST_ID = uuid.UUID(int=0xFA57)


def decision_for(request: RequestStart, **overrides: object) -> ServedDecision:
    values: dict[str, object] = {
        "route_id": request.id,
        "request_id": request.request_id,
        "org_id": request.org_id,
        "project_id": request.project_id,
        "policy_version_id": request.policy_version_id,
        "task_class": "classify",
        "strategy": "weighted",
        "selected_alias": "fast",
        "selected_deployment_id": FAST_ID,
        "reason": "HIGHEST_ELIGIBLE_WEIGHTED_SCORE",
        "schema_version": 1,
        "explanation": {"selected_deployment": "fast", "candidates": [{"deployment": "fast"}]},
        "margin": {"runner_up_deployment": "cheap", "score_margin": 0.0625},
        "evaluation_ms": 0.1234,
    }
    return ServedDecision(**{**values, **overrides})  # type: ignore[arg-type]


async def test_the_decision_is_stored_with_its_request(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    request = start()
    decision = decision_for(request)

    await ledger.begin(request, decision)

    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(routing_decisions))).one()
        request_row = (await connection.execute(sa.select(inference_requests))).one()
    assert row.id == request_row.id == request.id  # they share their id
    assert row.request_id == request.request_id
    assert (row.org_id, row.project_id) == (ORG, PROJECT)
    assert row.policy_version_id == request.policy_version_id
    assert (row.strategy, row.selected_alias) == ("weighted", "fast")
    assert row.selected_deployment_id == FAST_ID
    assert row.reason == "HIGHEST_ELIGIBLE_WEIGHTED_SCORE"
    assert row.candidate_snapshot["candidates"] == [{"deployment": "fast"}]
    assert row.margin == {"runner_up_deployment": "cheap", "score_margin": 0.0625}
    assert Decimal(row.evaluation_ms) == Decimal("0.123")
    assert row.created_at is not None


async def test_a_refusal_is_stored_without_a_selection(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    request = start()
    await ledger.begin(
        request,
        decision_for(request, selected_alias=None, reason="NO_ELIGIBLE_CANDIDATE", margin=None),
    )

    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(routing_decisions))).one()
    assert row.selected_alias is None
    assert row.margin is None


async def test_neither_is_stored_without_the_other(engine: AsyncEngine, ledger: SqlLedger) -> None:
    """One transaction: a decision that cannot be written takes its request with it."""
    first = start()
    await ledger.begin(first, decision_for(first))
    second = start()

    with pytest.raises(sa.exc.IntegrityError):  # the same decision id again
        await ledger.begin(second, decision_for(second, route_id=first.id))

    async with engine.connect() as connection:
        requests = (await connection.execute(sa.select(inference_requests.c.id))).scalars().all()
        decisions = (await connection.execute(sa.select(routing_decisions.c.id))).scalars().all()
    assert list(requests) == [first.id]
    assert list(decisions) == [first.id]


async def test_no_budget_no_reservation(ledger: SqlLedger) -> None:
    request = start()
    await ledger.begin(request)

    reservation = await ledger.reserve(
        request, ordinal=1, amount_usd=Decimal("1"), expires_at=LATER
    )

    assert reservation.status is ReservationStatus.NOT_NEEDED


async def test_a_hard_budget_reserves_until_it_is_full(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    budget = await add_budget(engine, "0.10")
    request = start()
    await ledger.begin(request)

    first = await ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.06"), expires_at=LATER)
    second = await ledger.reserve(request, ordinal=2, amount_usd=Decimal("0.06"), expires_at=LATER)

    assert first.status is ReservationStatus.RESERVED
    assert second.status is ReservationStatus.DENIED
    assert await counters(engine, budget) == (Decimal(0), Decimal("0.06"), Decimal(0))


async def test_a_soft_budget_never_refuses(engine: AsyncEngine, ledger: SqlLedger) -> None:
    budget = await add_budget(engine, "0.10", mode="soft")
    request = start()
    await ledger.begin(request)

    results = [
        await ledger.reserve(request, ordinal=i, amount_usd=Decimal("0.06"), expires_at=LATER)
        for i in range(3)
    ]

    assert all(r.status is ReservationStatus.RESERVED for r in results)
    assert (await counters(engine, budget))[1] == Decimal("0.18")


async def test_every_budget_must_have_room(engine: AsyncEngine, ledger: SqlLedger) -> None:
    roomy = await add_budget(engine, "10", period="monthly")
    tight = await add_budget(engine, "0.05", period="daily")
    request = start()
    await ledger.begin(request)

    denied = await ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.06"), expires_at=LATER)

    assert denied.status is ReservationStatus.DENIED
    # Nothing was held against the budget that had room: the transaction rolled back.
    async with ledger._engine.connect() as connection:
        held = (
            await connection.execute(
                sa.select(sa.func.coalesce(sa.func.sum(budget_periods.c.reserved_usd), 0)).where(
                    budget_periods.c.budget_id.in_([roomy, tight])
                )
            )
        ).scalar_one()
    assert Decimal(str(held)) == 0


async def test_settling_moves_the_hold_into_spend(engine: AsyncEngine, ledger: SqlLedger) -> None:
    budget = await add_budget(engine, "1")
    request = start()
    await ledger.begin(request)
    reservation = await ledger.reserve(
        request, ordinal=1, amount_usd=Decimal("0.5"), expires_at=LATER
    )

    await ledger.record_attempt(
        attempt(request, cost=CostRecord(Decimal("0.2"), "calculated_from_reported_usage", False)),
        reservation,
    )

    assert await counters(engine, budget) == (Decimal("0.2"), Decimal(0), Decimal(0))


async def test_an_uncertain_cost_is_charged_and_marked(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    budget = await add_budget(engine, "1")
    request = start()
    await ledger.begin(request)
    reservation = await ledger.reserve(
        request, ordinal=1, amount_usd=Decimal("0.5"), expires_at=LATER
    )

    await ledger.record_attempt(
        attempt(request, cost=CostRecord(Decimal("0.5"), "reservation_upper_bound", True)),
        reservation,
    )

    assert await counters(engine, budget) == (Decimal("0.5"), Decimal(0), Decimal("0.5"))


async def test_a_released_hold_costs_nothing(engine: AsyncEngine, ledger: SqlLedger) -> None:
    budget = await add_budget(engine, "1")
    request = start()
    await ledger.begin(request)
    reservation = await ledger.reserve(
        request, ordinal=1, amount_usd=Decimal("0.5"), expires_at=LATER
    )

    await ledger.release(reservation)
    await ledger.release(reservation)  # twice is harmless

    assert await counters(engine, budget) == (Decimal(0), Decimal(0), Decimal(0))


async def test_expired_reservations_are_charged_at_their_upper_bound_once(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    budget = await add_budget(engine, "1")
    request = start()
    await ledger.begin(request)
    past = datetime.now(UTC) - timedelta(seconds=1)
    held = await ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.3"), expires_at=past)
    await ledger.reserve(request, ordinal=2, amount_usd=Decimal("0.1"), expires_at=LATER)

    first = await ledger.expire_reservations(datetime.now(UTC))
    again = await ledger.expire_reservations(datetime.now(UTC))
    # A late settlement of the expired reservation changes nothing.
    await ledger.record_attempt(
        attempt(request, cost=CostRecord(Decimal("0.01"), "calculated_from_reported_usage", False)),
        held,
    )

    assert (first, again) == (1, 0)
    assert await counters(engine, budget) == (Decimal("0.3"), Decimal("0.1"), Decimal("0.3"))
    async with engine.connect() as connection:
        states = sorted(
            (await connection.execute(sa.select(budget_reservations.c.state))).scalars()
        )
    assert states == ["expired", "reserved"]


async def test_a_new_budget_starts_from_what_the_period_already_cost(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    # Spend recorded before the budget existed still counts against it.
    earlier = start()
    await ledger.begin(earlier)
    await ledger.record_attempt(
        attempt(earlier, cost=CostRecord(Decimal("0.4"), "calculated_from_reported_usage", False)),
        None,
    )
    budget = await add_budget(engine, "0.5")
    request = start()
    await ledger.begin(request)

    denied = await ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.2"), expires_at=LATER)
    allowed = await ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.1"), expires_at=LATER)

    assert denied.status is ReservationStatus.DENIED
    assert allowed.status is ReservationStatus.RESERVED
    assert (await counters(engine, budget))[0] == Decimal("0.4")


async def test_concurrent_reservations_never_overspend_a_hard_budget(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    budget = await add_budget(engine, "1.00")
    requests = [start() for _ in range(25)]
    for request in requests:
        await ledger.begin(request)

    results = await asyncio.gather(
        *(
            ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.15"), expires_at=LATER)
            for request in requests
        )
    )

    granted = [r for r in results if r.status is ReservationStatus.RESERVED]
    assert len(granted) == 6  # 6 x 0.15 = 0.90; a seventh would pass 1.00
    spent, reserved, _ = await counters(engine, budget)
    assert spent + reserved <= Decimal("1.00")


async def test_the_routing_view_reports_the_tightest_hard_budget(
    engine: AsyncEngine, ledger: SqlLedger
) -> None:
    await add_budget(engine, "5", period="monthly")
    await add_budget(engine, "1", period="daily")
    await add_budget(engine, "0.01", period="weekly_is_not_a_period", mode="soft")
    request = start()
    await ledger.begin(request)
    await ledger.reserve(request, ordinal=1, amount_usd=Decimal("0.25"), expires_at=LATER)

    async with engine.connect() as connection:
        view = await budget_view(
            connection, org_id=ORG, project_id=PROJECT, today=datetime.now(UTC).date()
        )
        empty = await budget_view(
            connection, org_id=ORG, project_id=uuid.UUID(int=77), today=datetime.now(UTC).date()
        )

    assert view.remaining_usd == Decimal("0.75")
    assert empty.remaining_usd is None


def test_periods_are_utc_days_and_calendar_months() -> None:
    day = date(2026, 12, 10)

    assert period_start("daily", day) == day
    assert period_start("monthly", day) == date(2026, 12, 1)
