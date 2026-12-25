"""Rows committed together in one round trip (``app/writes.py``, ADR 0045).

The tests run on SQLite, which has no data-modifying ``WITH``; what PostgreSQL is sent is
checked here as text, and run by the Compose smoke test.
"""

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app import writes
from app.writes import Write, Writer, insert_row, write_within

pytestmark = pytest.mark.anyio

metadata = sa.MetaData()
parents = sa.Table(
    "parents",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("name", sa.String),
)
children = sa.Table(
    "children",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("parent_id", sa.Uuid),
    sa.Column("name", sa.String),
)
A, B = uuid.UUID(int=1), uuid.UUID(int=2)
POSTGRESQL = PGDialect_psycopg()  # type: ignore[no-untyped-call]


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'writes.sqlite').as_posix()}")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    yield created
    await created.dispose()


async def names(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        found = [
            *(await connection.execute(sa.select(parents.c.name))).scalars(),
            *(await connection.execute(sa.select(children.c.name))).scalars(),
        ]
    return sorted(found)


async def test_writes_are_committed_together(engine: AsyncEngine) -> None:
    await Writer(engine).commit(
        insert_row(parents, {"id": A, "name": "parent"}),
        insert_row(children, {"id": B, "parent_id": A, "name": "child"}),
    )

    assert await names(engine) == ["child", "parent"]


async def test_one_that_fails_takes_the_others_with_it(engine: AsyncEngine) -> None:
    writer = Writer(engine)
    await writer.commit(insert_row(children, {"id": B, "parent_id": A, "name": "first"}))

    with pytest.raises(sa.exc.IntegrityError):
        await writer.commit(
            insert_row(parents, {"id": A, "name": "parent"}),
            insert_row(children, {"id": B, "parent_id": A, "name": "again"}),
        )

    assert await names(engine) == ["first"]


async def test_writes_can_join_the_callers_transaction(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await write_within(connection, insert_row(parents, {"id": A, "name": "parent"}))
        await connection.rollback()  # the rest of the transaction failed

    assert await names(engine) == []


def test_postgresql_is_sent_one_statement() -> None:
    parent = insert_row(parents, {"id": A, "name": "parent"})
    child = insert_row(children, {"id": B, "parent_id": A, "name": "child"})

    combined = writes._together((parent.statement, child.statement))
    sql = " ".join(str(combined.compile(dialect=POSTGRESQL)).split())

    assert sql.startswith("WITH write_1 AS (INSERT INTO parents (id, name) VALUES (")
    assert ") INSERT INTO children (id, parent_id, name) VALUES (" in sql
    # Each table's values have names of their own, so one never fills in for the other's.
    assert not parent.values.keys() & child.values.keys()


def test_statements_are_built_once() -> None:
    first = insert_row(parents, {"id": A, "name": "one"})
    second = insert_row(parents, {"id": B, "name": "two"})
    other = insert_row(children, {"id": B, "parent_id": A, "name": "child"})

    assert first.statement is second.statement
    assert first.values != second.values
    together = writes._together((first.statement, other.statement))
    assert together is writes._together((second.statement, other.statement))


class _PostgresConnection:
    """Enough of a connection to see that nothing is sent."""

    dialect = POSTGRESQL

    async def execute(self, *_: object) -> None:
        raise AssertionError("nothing should be sent")


async def test_two_rows_of_one_table_are_refused_rather_than_mixed_up() -> None:
    rows: list[Write] = [
        insert_row(parents, {"id": A, "name": "one"}),
        insert_row(parents, {"id": B, "name": "two"}),
    ]

    with pytest.raises(ValueError, match="share a parameter name"):
        await write_within(_PostgresConnection(), *rows)  # type: ignore[arg-type]
