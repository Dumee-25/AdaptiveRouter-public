"""The budget statements PostgreSQL is sent (``app/metering/budgets.py``, ADR 0045).

The tests run on SQLite, which cannot run them: what they do to real counters under
concurrent requests is checked by the Compose smoke test. Here is what must hold of the
statements themselves, and which of the two ways a reservation takes.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.ext.asyncio import create_async_engine

from app.metering import budgets
from app.metering.ledger import (
    RequestStart,
    Reservation,
    ReservationStatus,
    SqlLedger,
)
from app.metering.tables import budget_reservations

pytestmark = pytest.mark.anyio

POSTGRESQL = PGDialect_psycopg()  # type: ignore[no-untyped-call]
BUDGET = uuid.UUID(int=7)


def compiled(statement: Any, parameters: dict[str, Any]) -> tuple[str, set[str]]:
    """The SQL and its parameters as executing it with these would send them."""
    result = statement.compile(dialect=POSTGRESQL, column_keys=list(parameters))
    return " ".join(str(result).split()), set(result.params)


HOLD = dict.fromkeys(
    (
        "held_project_id",
        "held_org_id",
        "held_day",
        "held_month",
        "held_usd",
        "held_at",
        "held_id",
        "held_request_id",
        "held_attempt_ordinal",
        "held_expires_at",
    )
)
SETTLE = dict.fromkeys(
    ("settled_id", "settled_state", "settled_amount", "settled_uncertain", "settled_time")
)


@pytest.mark.parametrize(
    ("statement", "parameters"), [(budgets.hold_all, HOLD), (budgets.settlement, SETTLE)]
)
def test_every_parameter_is_given_by_name(statement: Any, parameters: dict[str, Any]) -> None:
    """One SQLAlchemy added by itself, or took for a column's value, would have no value."""
    _, needed = compiled(statement(), parameters)

    assert needed == parameters.keys()
    assert not needed & set(budget_reservations.c.keys())


def test_a_hold_locks_the_counters_before_it_compares_them() -> None:
    sql, _ = compiled(budgets.hold_all(), HOLD)

    # What is compared with the limit is read from the locked rows, in one order.
    assert "ORDER BY budget_periods.budget_id FOR UPDATE OF budget_periods" in sql
    assert sql.index("FOR UPDATE") < sql.index("UPDATE budget_periods SET")
    # All of the project's budgets, or no reservation.
    assert "FROM budgets) AND bool_and(counters.has_room)" in sql
    assert "FROM held HAVING count(*) > 0" in sql


def test_a_settlement_changes_only_what_an_open_reservation_held() -> None:
    sql, _ = compiled(budgets.settlement(), SETTLE)

    assert "AND budget_reservations.state = 'reserved' RETURNING" in sql
    assert "FROM closed_reservation JOIN jsonb_array_elements(" in sql
    assert "ORDER BY budget_periods.budget_id FOR UPDATE OF budget_periods" in sql


def test_the_limit_of_a_soft_budget_has_a_type() -> None:
    """It is NULL, and PostgreSQL refuses a parameter whose type it cannot tell."""
    sql, _ = compiled(budgets.hold(), {})

    assert "CAST(%(held_limit)s AS NUMERIC(18, 8)) IS NULL" in sql


def reservation() -> dict[str, Any]:
    return {"ordinal": 1, "amount_usd": Decimal("0.1"), "expires_at": datetime.now(UTC)}


REQUEST = RequestStart(
    id=uuid.UUID(int=1),
    request_id="req_1",
    org_id=uuid.UUID(int=2),
    project_id=uuid.UUID(int=3),
    key_id=None,
    policy_version_id=None,
    requested_model="tenax/auto",
    task_class="general",
    streamed=False,
    started_at=datetime.now(UTC),
)


@pytest.fixture
def postgresql_ledger(monkeypatch: pytest.MonkeyPatch) -> SqlLedger:
    """A ledger that takes PostgreSQL's path, on a database without any table."""
    ledger = SqlLedger(create_async_engine("sqlite+aiosqlite://"))
    monkeypatch.setattr(ledger, "_postgresql", True)
    return ledger


async def test_a_hold_that_worked_needs_nothing_else(
    postgresql_ledger: SqlLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = Reservation(
        ReservationStatus.RESERVED, uuid.UUID(int=9), Decimal("0.1"), ((BUDGET, date.today()),)
    )

    async def hold_all(*_: Any) -> Reservation:
        return held

    monkeypatch.setattr(postgresql_ledger, "_hold_all", hold_all)

    assert await postgresql_ledger.reserve(REQUEST, **reservation()) is held


async def test_a_hold_that_held_nothing_is_looked_into(
    postgresql_ledger: SqlLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hold_all(*_: Any) -> None:
        return None

    monkeypatch.setattr(postgresql_ledger, "_hold_all", hold_all)

    with pytest.raises(sa.exc.OperationalError, match="budget_accounts"):
        await postgresql_ledger.reserve(REQUEST, **reservation())
