"""Rows that are committed together, in one round trip (ADR 0045).

A transaction costs the gateway a round trip for ``BEGIN``, one for each row and one for
``COMMIT``, and every one of them waits behind the other requests on the event loop. On
PostgreSQL several writes can be one statement: all but the last become data-modifying
``WITH`` queries of the last one. A statement run outside a transaction is a transaction
of its own, so the rows are still stored together or not at all, and a foreign key from
one of them to another still holds (it is checked at the end of the statement).

What the caller loses is the moment between the writes and the commit. A statement whose
answer never came may have been committed, as a ``COMMIT`` whose answer never came always
could have been.

The statements are built once: building one, and the key SQLAlchemy finds its compiled form
by, is work on the event loop, so callers pass column values and never build SQL per
request. SQLite (the tests) has no data-modifying ``WITH``: there the same statements run
one after another in a transaction.
"""

import functools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

Statement = sa.Insert | sa.Update


@dataclass(frozen=True, slots=True)
class Write:
    """One statement, built once and shared, and this call's values for it."""

    statement: Statement
    values: Mapping[str, Any]


def insert_row(table: sa.Table, values: Mapping[str, Any]) -> Write:
    """One new row, given its columns' values."""
    return Write(
        _insert(table, tuple(values)),
        {_parameter(table, column): value for column, value in values.items()},
    )


class Writer:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        # One statement outside a transaction commits by itself. Shares the engine's pool.
        self._single = engine.execution_options(isolation_level="AUTOCOMMIT")

    async def commit(self, *writes: Write) -> None:
        """Commit these writes, all or none."""
        if len(writes) == 1 or self._engine.dialect.name == "postgresql":
            async with self._single.connect() as connection:
                await write_within(connection, *writes)
        else:
            async with self._engine.begin() as connection:
                await write_within(connection, *writes)


async def write_within(connection: AsyncConnection, *writes: Write) -> None:
    """The same writes, as part of the caller's transaction."""
    if len(writes) > 1 and connection.dialect.name == "postgresql":
        values: dict[str, Any] = {}
        for each in writes:
            if values.keys() & each.values.keys():
                raise ValueError("two writes of one statement share a parameter name")
            values.update(each.values)
        await connection.execute(_together(tuple(each.statement for each in writes)), values)
        return
    for each in writes:
        await connection.execute(each.statement, each.values)


def _parameter(table: sa.Table, column: str) -> str:
    # Not the column's own name: SQLAlchemy reserves those, and two tables share many.
    return f"{table.name}_{column}"


@functools.cache
def _insert(table: sa.Table, columns: tuple[str, ...]) -> sa.Insert:
    return sa.insert(table).values(
        {
            column: sa.bindparam(_parameter(table, column), type_=table.c[column].type)
            for column in columns
        }
    )


@functools.cache
def _together(statements: Sequence[Statement]) -> Statement:
    """One statement that runs all of these (PostgreSQL).

    Cached by the statements themselves, which are module-level or cached, so this holds
    one entry per place in the code that writes several rows.
    """
    *others, last = statements
    return last.add_cte(*(each.cte(f"write_{n}") for n, each in enumerate(others, start=1)))
