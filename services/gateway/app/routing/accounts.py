"""Looking up one provider account, for the control plane's verification requests.

Request routing reads accounts through the catalog (``catalog_store``). Verifying
an account is different: it may be ``pending`` and have no deployment yet, and it
is asked for by id. The organization is part of the lookup, so an id that belongs
to another organization is simply not found.
"""

from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from app.routing.tables import provider_accounts


@dataclass(frozen=True, slots=True)
class AccountRecord:
    org_id: UUID
    provider_account_id: UUID
    provider_type: str
    base_url: str
    status: str
    # Sealed, and kept out of any repr. Opened only to make the one probe call.
    sealed_credential: bytes | None = field(default=None, repr=False)


class AccountStore(Protocol):
    async def find_account(self, org_id: UUID, provider_account_id: UUID) -> AccountRecord | None:
        """The account, if it exists and belongs to that organization."""
        ...


class NoAccounts:
    """For an application started without a database (tests): there is nothing to find."""

    async def find_account(self, org_id: UUID, provider_account_id: UUID) -> AccountRecord | None:
        return None


class SqlAccountStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def find_account(self, org_id: UUID, provider_account_id: UUID) -> AccountRecord | None:
        statement = sa.select(
            provider_accounts.c.id,
            provider_accounts.c.org_id,
            provider_accounts.c.provider_type,
            provider_accounts.c.base_url,
            provider_accounts.c.status,
            provider_accounts.c.secret_sealed,
        ).where(provider_accounts.c.id == provider_account_id, provider_accounts.c.org_id == org_id)
        async with self._engine.connect() as connection:
            row = (await connection.execute(statement)).first()
        if row is None:
            return None
        return AccountRecord(
            org_id=row.org_id,
            provider_account_id=row.id,
            provider_type=row.provider_type,
            base_url=row.base_url,
            status=row.status,
            sealed_credential=None if row.secret_sealed is None else bytes(row.secret_sealed),
        )
