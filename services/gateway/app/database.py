"""The gateway's PostgreSQL connections give up on a cancelled query at once (ADR 0044).

When a query is cancelled (its timeout ran out, or its client went away), psycopg asks the
server to cancel it and then waits for the query to end, up to 5 s for each, before the
cancellation reaches the caller. Against a database that has stalled, a 2 s timeout held
a request for 12 s.

``CloseOnCancelConnection`` closes the connection instead, which is what psycopg itself
does once those 10 s are up. The caller's timeout is then the most it waits. The pool
discards the closed connection, and PostgreSQL ends the query and rolls back its
transaction when it next finds the client gone. Nothing else about the connection
changes: a query that is not cancelled runs exactly as before.
"""

import asyncio
from typing import Any

import psycopg
from psycopg import pq, waiting
from psycopg.abc import PQGen
from sqlalchemy.engine import make_url

# What psycopg treats as an interruption of a wait (``connection_async._INTERRUPTED``).
_INTERRUPTED = (asyncio.CancelledError, KeyboardInterrupt, SystemExit)
# psycopg's own default for ``wait`` (``connection_async._WAIT_INTERVAL``).
WAIT_INTERVAL = 0.1


class CloseOnCancelConnection(psycopg.AsyncConnection[Any]):
    """A psycopg connection whose cancelled query closes it instead of being cancelled
    on the server. Every statement psycopg runs goes through ``wait``."""

    async def wait[RV](
        self,
        gen: PQGen[RV],
        interval: float = WAIT_INTERVAL,
        timeout: float | None = None,  # noqa: ASYNC109 - psycopg's own signature
    ) -> RV:
        try:
            return await waiting.wait_async(
                gen, self.pgconn.socket, interval=interval, timeout=timeout
            )
        except _INTERRUPTED:
            if self.pgconn.transaction_status == pq.TransactionStatus.ACTIVE:
                self.pgconn.finish()
            raise


def connect_args(url: str) -> dict[str, Any]:
    """What ``create_async_engine`` needs to make its connections with
    ``CloseOnCancelConnection`` (psycopg only; other drivers are left as they are)."""
    if make_url(url).get_driver_name() != "psycopg":
        return {}
    return {"async_creator_fn": CloseOnCancelConnection.connect}
