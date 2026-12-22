"""Looking up a virtual key.

Lookups go to the database on every request. There is no cache: a revoked or
expired key must stop working immediately (SPEC.md section 18.3), and a short
TTL cache would keep accepting it. Revisit with explicit invalidation if the
lookup ever shows up in the latency budget.
"""

import functools
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.tables import organizations, projects, virtual_api_keys


@dataclass(frozen=True, slots=True)
class KeyRecord:
    key_id: uuid.UUID
    key_prefix: str
    org_id: uuid.UUID
    project_id: uuid.UUID
    org_status: str
    environment: str
    task_classes: tuple[str, ...]
    scopes: frozenset[str]
    expires_at: datetime | None
    revoked_at: datetime | None
    rate_limit_rpm: int | None = None
    rate_limit_tpm: int | None = None
    max_concurrent_requests: int | None = None


class KeyStore(Protocol):
    async def find(self, key_hash: str) -> KeyRecord | None:
        """The key with this hash and the project it belongs to, or None."""
        ...

    async def ping(self) -> bool:
        """Whether the store is reachable and has the tables key lookup needs."""
        ...


def _utc(value: datetime | None) -> datetime | None:
    # SQLite returns naive timestamps; everything is stored in UTC.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(item for item in value if isinstance(item, str))
    return ()


class SqlKeyStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        # Reads run without a transaction: under READ COMMITTED each statement takes
        # its own snapshot either way, and this saves a BEGIN and a ROLLBACK round trip
        # per read. It shares the engine's pool.
        self._reads = engine.execution_options(isolation_level="AUTOCOMMIT")

    async def find(self, key_hash: str) -> KeyRecord | None:
        async with self._reads.connect() as connection:
            row = (await connection.execute(_key_statement(), {"key_hash": key_hash})).first()
        if row is None:
            return None
        return KeyRecord(
            key_id=row.id,
            key_prefix=row.key_prefix,
            org_id=row.org_id,
            project_id=row.project_id,
            org_status=row.org_status,
            environment=row.environment,
            task_classes=_strings(row.task_classes),
            scopes=frozenset(_strings(row.scopes)),
            expires_at=_utc(row.expires_at),
            revoked_at=_utc(row.revoked_at),
            rate_limit_rpm=row.rate_limit_rpm,
            rate_limit_tpm=row.rate_limit_tpm,
            max_concurrent_requests=row.max_concurrent_requests,
        )

    async def ping(self) -> bool:
        try:
            async with self._engine.connect() as connection:
                await connection.execute(sa.select(virtual_api_keys.c.id).limit(1))
        except sa.exc.SQLAlchemyError:
            return False
        return True


@functools.cache
def _key_statement() -> sa.Select[Any]:
    """The key lookup, built once with its parameter bound per call."""
    return (
        sa.select(
            virtual_api_keys.c.id,
            virtual_api_keys.c.key_prefix,
            virtual_api_keys.c.org_id,
            virtual_api_keys.c.project_id,
            virtual_api_keys.c.scopes,
            virtual_api_keys.c.expires_at,
            virtual_api_keys.c.revoked_at,
            virtual_api_keys.c.rate_limit_rpm,
            virtual_api_keys.c.rate_limit_tpm,
            virtual_api_keys.c.max_concurrent_requests,
            projects.c.environment,
            projects.c.task_classes,
            organizations.c.status.label("org_status"),
        )
        .select_from(
            virtual_api_keys.join(
                projects,
                sa.and_(
                    projects.c.id == virtual_api_keys.c.project_id,
                    projects.c.org_id == virtual_api_keys.c.org_id,
                ),
            ).join(organizations, organizations.c.id == virtual_api_keys.c.org_id)
        )
        .where(virtual_api_keys.c.key_hash == sa.bindparam("key_hash", type_=sa.String))
    )
