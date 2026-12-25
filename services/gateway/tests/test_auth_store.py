"""SqlKeyStore against SQLite (aiosqlite).

This checks the lookup's logic: the joins, tenant consistency and type
normalisation. That the gateway's table definitions match the real migrated
PostgreSQL schema is checked by the Compose smoke test.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth.store import SqlKeyStore
from app.auth.tables import metadata, organizations, projects, virtual_api_keys

pytestmark = pytest.mark.anyio

ORG = uuid.UUID(int=10)
OTHER_ORG = uuid.UUID(int=11)
PROJECT = uuid.UUID(int=20)
KEY_ID = uuid.UUID(int=30)


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
        await connection.execute(
            sa.insert(organizations),
            [
                {"id": ORG, "status": "active"},
                {"id": OTHER_ORG, "status": "suspended"},
            ],
        )
        await connection.execute(
            sa.insert(projects),
            {
                "id": PROJECT,
                "org_id": ORG,
                "environment": "development",
                "task_classes": ["general", "classify"],
            },
        )
    yield engine
    await engine.dispose()


async def add_key(engine: AsyncEngine, key_hash: str, **values: object) -> None:
    row = {
        "id": uuid.uuid4(),
        "org_id": ORG,
        "project_id": PROJECT,
        "key_prefix": "tx_test_abcd",
        "key_hash": key_hash,
        "scopes": ["inference"],
        "expires_at": None,
        "revoked_at": None,
    } | values
    async with engine.begin() as connection:
        await connection.execute(sa.insert(virtual_api_keys), row)


async def test_finds_a_key_with_its_project_and_organization(engine: AsyncEngine) -> None:
    await add_key(engine, "a" * 64, id=KEY_ID)

    record = await SqlKeyStore(engine).find("a" * 64)

    assert record is not None
    assert record.key_id == KEY_ID
    assert record.org_id == ORG
    assert record.project_id == PROJECT
    assert record.org_status == "active"
    assert record.environment == "development"
    assert record.task_classes == ("general", "classify")
    assert record.scopes == {"inference"}
    assert record.key_prefix == "tx_test_abcd"
    assert record.expires_at is None
    assert record.revoked_at is None


async def test_unknown_hash_is_none(engine: AsyncEngine) -> None:
    await add_key(engine, "a" * 64)

    assert await SqlKeyStore(engine).find("b" * 64) is None


async def test_timestamps_come_back_as_utc(engine: AsyncEngine) -> None:
    moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    await add_key(engine, "c" * 64, expires_at=moment, revoked_at=moment)

    record = await SqlKeyStore(engine).find("c" * 64)

    assert record is not None
    assert record.expires_at == moment
    assert record.expires_at is not None
    assert record.expires_at.tzinfo is not None  # SQLite stores naive values; none leak out
    assert record.revoked_at == moment


async def test_a_key_that_disagrees_with_its_project_org_is_not_found(
    engine: AsyncEngine,
) -> None:
    # The composite foreign key forbids this row in PostgreSQL; the query defends anyway.
    await add_key(engine, "d" * 64, org_id=OTHER_ORG)

    assert await SqlKeyStore(engine).find("d" * 64) is None


async def test_unexpected_json_shapes_become_empty_not_errors(engine: AsyncEngine) -> None:
    await add_key(engine, "e" * 64, scopes={"not": "a list"})

    record = await SqlKeyStore(engine).find("e" * 64)

    assert record is not None
    assert record.scopes == frozenset()


async def test_ping_is_true_when_the_tables_exist(engine: AsyncEngine) -> None:
    assert await SqlKeyStore(engine).ping() is True


async def test_the_key_store_reads_without_a_transaction(engine: AsyncEngine) -> None:
    """A transaction's ROLLBACK costs a round trip, and psycopg then forgets the statements
    it prepared on that connection (ADR 0045). The readiness probe runs every few seconds."""
    levels: set[Any] = set()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(connection: sa.Connection, *_: Any) -> None:
        levels.add(connection.get_execution_options().get("isolation_level"))

    keys = SqlKeyStore(engine)
    assert await keys.ping() is True
    assert await keys.find("0" * 64) is None

    assert levels == {"AUTOCOMMIT"}


async def test_ping_is_false_when_the_schema_is_missing() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        assert await SqlKeyStore(engine).ping() is False
    finally:
        await engine.dispose()
