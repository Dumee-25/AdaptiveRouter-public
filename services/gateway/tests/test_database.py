"""The gateway's connections give up on a cancelled query at once (ADR 0044).

psycopg's own connection asks the server to cancel the query and waits up to 10 s for it,
which against a stalled database held a request long past its timeout. libpq is replaced
here by a stand-in, so these tests need no server; the load test's database pause checks
the same against a real one.
"""

import asyncio
import inspect
import time
from typing import Any

import psycopg
import pytest
from psycopg import pq, waiting

from app import database
from app.database import CloseOnCancelConnection, connect_args

pytestmark = pytest.mark.anyio


class FakePGconn:
    """What ``wait`` and psycopg's constructor touch of a libpq connection."""

    socket = 0

    def __init__(self, transaction_status: pq.TransactionStatus) -> None:
        self.transaction_status = transaction_status
        self.status = pq.ConnStatus.OK
        self.notice_handler: Any = None
        self.notify_handler: Any = None
        self.finished = False

    def finish(self) -> None:
        self.finished = True
        self.status = pq.ConnStatus.BAD


def connection(status: pq.TransactionStatus) -> tuple[CloseOnCancelConnection, FakePGconn]:
    pgconn = FakePGconn(status)
    return CloseOnCancelConnection(pgconn), pgconn  # type: ignore[arg-type]


def no_statement() -> Any:
    """The statement's generator: the stand-in for the network never runs it."""
    return iter(())


async def no_answer(gen: Any, fileno: int, **options: Any) -> Any:
    """A database that has stopped answering."""
    await asyncio.sleep(3600)


async def test_a_cancelled_query_closes_its_connection_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(waiting, "wait_async", no_answer)
    conn, pgconn = connection(pq.TransactionStatus.ACTIVE)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await conn.wait(no_statement())

    assert time.monotonic() - started < 0.5
    assert pgconn.finished
    assert conn.closed


async def test_a_cancelled_wait_with_no_query_running_leaves_the_connection_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(waiting, "wait_async", no_answer)
    conn, pgconn = connection(pq.TransactionStatus.IDLE)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await conn.wait(no_statement())

    assert not pgconn.finished
    pgconn.finish()  # so psycopg does not warn about an open connection


async def test_an_answer_comes_back_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(gen: Any, fileno: int, **options: Any) -> int:
        return 42

    monkeypatch.setattr(waiting, "wait_async", answer)
    conn, pgconn = connection(pq.TransactionStatus.IDLE)

    assert await conn.wait(no_statement()) == 42
    pgconn.finish()


def test_it_mirrors_psycopgs_own_wait() -> None:
    """psycopg runs every statement through ``wait``. If an upgrade changes it, this
    override has to be looked at again (ADR 0044)."""
    theirs = inspect.signature(psycopg.AsyncConnection.wait).parameters
    ours = inspect.signature(CloseOnCancelConnection.wait).parameters
    assert list(theirs) == list(ours) == ["self", "gen", "interval", "timeout"]
    assert theirs["interval"].default == database.WAIT_INTERVAL
    assert theirs["timeout"].default is None


def test_the_gateway_engine_makes_its_connections_with_it() -> None:
    url = "postgresql+psycopg://user:placeholder@127.0.0.1:5432/tenax"
    assert connect_args(url) == {
        "async_creator_fn": CloseOnCancelConnection.connect,
        "prepare_threshold": 1,
    }
    assert connect_args("sqlite+aiosqlite:///:memory:") == {}
