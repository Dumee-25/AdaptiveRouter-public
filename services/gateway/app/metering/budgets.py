"""The statements that hold and settle budgets, built once (SPEC.md section 14.2, ADR 0045).

Every request of a project changes the same counter row of each of its budgets, so how long
a transaction keeps that row locked is how long the project's other requests wait for it.
On PostgreSQL a hold, and a settlement, is therefore one statement that commits by itself:
no lock waits for the gateway's event loop between two of a transaction's round trips.

``hold_all`` and ``settlement`` are that, for the ordinary case. The rest are the same work
one step at a time, inside a transaction: for what the single statement leaves (the first
hold of a period, a refusal, an expiry) and for SQLite, which the tests use.

Every statement that locks counters locks them in the order of their budgets' ids, so two
requests never deadlock.
"""

import functools
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.metering.tables import budget_accounts, budget_periods, budget_reservations


def bind(name: str, column: sa.Column[Any]) -> sa.BindParameter[Any]:
    return sa.bindparam(name, type_=column.type)


def _constant(text: str) -> sa.ColumnClause[str]:
    # Part of the SQL, never input.
    return sa.literal_column(f"'{text}'", sa.String)


# --- one statement each (PostgreSQL) ------------------------------------------------


@functools.cache
def hold_all() -> sa.sql.dml.ReturningInsert[Any]:
    """Hold an amount on every budget of a project and record the reservation, or neither.

    Returns the new reservation's allocations. No row means nothing was changed: the
    project has no budget, a period has no counter yet, or a hard budget has no room.

    ``counters`` locks the rows first and then reads what they hold, so what it compares
    with the limit is what the update adds to: concurrent requests cannot together hold
    more than a hard budget has.

    No parameter has the name of a column of the reservation: SQLAlchemy would take it for
    that column's value.
    """
    b, p, r = budget_accounts, budget_periods, budget_reservations
    amount = bind("held_usd", p.c.reserved_usd)
    budgets = (
        sa.select(
            b.c.id,
            sa.case(
                (b.c.period == _constant("monthly"), sa.bindparam("held_month", type_=sa.Date)),
                else_=sa.bindparam("held_day", type_=sa.Date),
            ).label("period_start"),
            b.c.limit_usd,
            b.c.limit_mode,
        )
        .where(
            b.c.project_id == bind("held_project_id", b.c.project_id),
            b.c.org_id == bind("held_org_id", b.c.org_id),
        )
        .cte("budgets")
    )
    counters = (
        sa.select(
            p.c.budget_id,
            p.c.period_start,
            sa.or_(
                # A soft budget is charged whatever it has left.
                budgets.c.limit_mode != _constant("hard"),
                p.c.spent_usd + p.c.reserved_usd + amount <= budgets.c.limit_usd,
            ).label("has_room"),
        )
        .select_from(
            p.join(
                budgets,
                sa.and_(p.c.budget_id == budgets.c.id, p.c.period_start == budgets.c.period_start),
            )
        )
        .order_by(p.c.budget_id)
        .with_for_update(of=p)
        .cte("counters")
    )
    all_have_room = sa.select(
        sa.and_(
            sa.func.count() == sa.select(sa.func.count()).select_from(budgets).scalar_subquery(),
            sa.func.bool_and(counters.c.has_room),
        )
    ).scalar_subquery()
    held = (
        sa.update(p)
        .where(
            p.c.budget_id == counters.c.budget_id,
            p.c.period_start == counters.c.period_start,
            all_have_room,
        )
        .values(reserved_usd=p.c.reserved_usd + amount, updated_at=bind("held_at", p.c.updated_at))
        .returning(p.c.budget_id, p.c.period_start)
        .cte("held")
    )
    allocation = sa.func.jsonb_build_object(
        _constant("budget_id"),
        held.c.budget_id,
        _constant("period_start"),
        held.c.period_start,
    )
    reservation = {
        "id": bind("held_id", r.c.id),
        "org_id": bind("held_org_id", r.c.org_id),
        "project_id": bind("held_project_id", r.c.project_id),
        "request_id": bind("held_request_id", r.c.request_id),
        "attempt_ordinal": bind("held_attempt_ordinal", r.c.attempt_ordinal),
        "reserved_usd": amount,
        "state": _constant("reserved"),
        "allocations": sa.func.jsonb_agg(
            postgresql.aggregate_order_by(allocation, held.c.budget_id)
        ),
        "created_at": bind("held_at", r.c.created_at),
        "expires_at": bind("held_expires_at", r.c.expires_at),
    }
    return (
        postgresql.insert(r)
        .from_select(
            list(reservation),
            sa.select(*reservation.values())
            .select_from(held)
            .having(sa.func.count() > sa.literal_column("0")),
        )
        .returning(r.c.allocations)
    )


@functools.cache
def settlement() -> sa.Update:
    """Close a reservation and move its hold into spend, if it is still open.

    The same rule as ``close_reservation`` and ``charge``: a reservation that was already
    settled or expired changes nothing.
    """
    p = budget_periods
    amount = bind("settled_amount", p.c.spent_usd)
    closed = close_reservation().cte("closed_reservation")
    allocation = sa.func.jsonb_array_elements(closed.c.allocations).table_valued(
        sa.column("value", postgresql.JSONB), name="allocation"
    )
    where = {
        name: allocation.c.value.op("->>")(_constant(name))
        for name in ("budget_id", "period_start")
    }
    counters = (
        sa.select(p.c.budget_id, p.c.period_start, closed.c.reserved_usd.label("held_usd"))
        .select_from(
            closed.join(allocation, sa.true()).join(
                p,
                sa.and_(
                    p.c.budget_id == sa.cast(where["budget_id"], sa.Uuid),
                    p.c.period_start == sa.cast(where["period_start"], sa.Date),
                ),
            )
        )
        .order_by(p.c.budget_id)
        .with_for_update(of=p)
        .cte("settled_counters")
    )
    return (
        sa.update(p)
        .where(p.c.budget_id == counters.c.budget_id, p.c.period_start == counters.c.period_start)
        .values(
            reserved_usd=p.c.reserved_usd - counters.c.held_usd,
            spent_usd=p.c.spent_usd + amount,
            uncertain_usd=p.c.uncertain_usd + bind("settled_uncertain", p.c.uncertain_usd),
            updated_at=bind("settled_time", p.c.updated_at),
        )
    )


# --- one step at a time, in the caller's transaction ----------------------------------


@functools.cache
def project_budgets() -> sa.Select[Any]:
    b = budget_accounts
    return (
        sa.select(b.c.id, b.c.period, b.c.limit_usd, b.c.limit_mode)
        .where(
            b.c.project_id == bind("project_id", b.c.project_id),
            b.c.org_id == bind("org_id", b.c.org_id),
        )
        .order_by(b.c.id)
    )


@functools.cache
def hold() -> sa.Update:
    """Hold an amount on a period's counter if its limit has room (no limit: always)."""
    p = budget_periods
    amount = bind("held_usd", p.c.reserved_usd)
    # Cast because PostgreSQL cannot tell the type of a parameter that is only NULL.
    limit = sa.cast(bind("held_limit", budget_accounts.c.limit_usd), p.c.spent_usd.type)
    return (
        sa.update(p)
        .where(
            p.c.budget_id == bind("held_budget_id", p.c.budget_id),
            p.c.period_start == bind("held_period", p.c.period_start),
            sa.or_(limit.is_(None), p.c.spent_usd + p.c.reserved_usd + amount <= limit),
        )
        .values(reserved_usd=p.c.reserved_usd + amount, updated_at=bind("held_at", p.c.updated_at))
    )


@functools.cache
def close_reservation() -> sa.sql.dml.ReturningUpdate[Any]:
    """Returns the hold and where it is held; no row if it was already closed.

    The state change is conditional, so a settlement and an expiry of the same
    reservation can never both be applied."""
    r = budget_reservations
    return (
        sa.update(r)
        .where(r.c.id == bind("settled_id", r.c.id), r.c.state == _constant("reserved"))
        .values(
            state=bind("settled_state", r.c.state),
            settled_usd=bind("settled_amount", r.c.settled_usd),
            settled_at=bind("settled_time", r.c.settled_at),
        )
        .returning(r.c.reserved_usd, r.c.allocations)
    )


@functools.cache
def charge() -> sa.Update:
    """Move a hold into spend."""
    p = budget_periods
    return (
        sa.update(p)
        .where(
            p.c.budget_id == bind("charged_budget_id", p.c.budget_id),
            p.c.period_start == bind("charged_period", p.c.period_start),
        )
        .values(
            reserved_usd=p.c.reserved_usd - bind("charged_held", p.c.reserved_usd),
            spent_usd=p.c.spent_usd + bind("charged_spent", p.c.spent_usd),
            uncertain_usd=p.c.uncertain_usd + bind("charged_uncertain", p.c.uncertain_usd),
            updated_at=bind("charged_at", p.c.updated_at),
        )
    )
