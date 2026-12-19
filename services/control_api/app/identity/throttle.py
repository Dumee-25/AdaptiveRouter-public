"""Attempts per client address: sign-in and sign-up (ADR 0036).

The per-account lock (``users.locked_until``) stops guessing one person's
password; it does nothing against one address trying many accounts, or creating
many. This counts attempts per address in a fixed window, in PostgreSQL, so every
control API instance shares the count, and the count is one atomic statement, so
concurrent attempts cannot slip past it.

The address is stored only as a SHA-256 (with the scope), and a row is useless once
its window has passed; ``app.retention`` deletes those.

Which address? By default the connection's peer. Behind the console the peer is
always the web server, so the web server relays the browser's address in
``x-tenax-client-ip`` and ``TRUST_CLIENT_IP_HEADER=true`` makes this service
believe it. Only do that where nothing but the web server can reach this service.
"""

import hashlib
import ipaddress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

import sqlalchemy as sa
from fastapi import Request
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.models import AuthThrottle
from app.settings import Settings

CLIENT_IP_HEADER = "x-tenax-client-ip"
UNKNOWN_CLIENT = "unknown"


@dataclass(frozen=True, slots=True)
class Limit:
    scope: str
    max_attempts: int
    window_seconds: int


def login_limit(settings: Settings) -> Limit:
    return Limit("login", settings.login_ip_max_attempts, settings.login_ip_window_seconds)


def signup_limit(settings: Settings) -> Limit:
    return Limit("signup", settings.signup_ip_max_attempts, settings.signup_ip_window_seconds)


def client_address(request: Request, settings: Settings) -> str:
    """The client's address, normalised; IPv6 addresses count per /64 (one subscriber)."""
    raw = request.headers.get(CLIENT_IP_HEADER) if settings.trust_client_ip_header else None
    if raw is None:
        raw = request.client.host if request.client else None
    if not raw:
        return UNKNOWN_CLIENT
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError:
        return UNKNOWN_CLIENT  # not an address: all such requests share one bucket
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


def _key_hash(scope: str, address: str) -> str:
    return hashlib.sha256(f"{scope}\x00{address}".encode()).hexdigest()


def _aware(value: datetime, now: datetime) -> datetime:
    """SQLite returns naive timestamps; everything is stored in UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=now.tzinfo)


def _retry_after(limit: Limit, started: datetime, now: datetime) -> int:
    remaining = _aware(started, now) + timedelta(seconds=limit.window_seconds) - now
    return max(1, int(remaining.total_seconds()))


def blocked(db: Session, limit: Limit, address: str, *, now: datetime) -> int | None:
    """Without counting: the seconds until an attempt is allowed, or None if it is now."""
    row = db.get(AuthThrottle, (limit.scope, _key_hash(limit.scope, address)))
    if row is None or row.attempts < limit.max_attempts:
        return None
    if _aware(row.window_start, now) <= now - timedelta(seconds=limit.window_seconds):
        return None  # that window has passed
    return _retry_after(limit, row.window_start, now)


def hit(db: Session, limit: Limit, address: str, *, now: datetime) -> int | None:
    """Count one attempt. None if it is allowed; otherwise the seconds until it would be.

    One statement: insert the first attempt of a window, or add one to the current
    window, or start a new window when the old one has passed. Commits.
    """
    table = cast(sa.Table, AuthThrottle.__table__)
    window_start = now - timedelta(seconds=limit.window_seconds)
    insert = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
    expired = table.c.window_start <= window_start
    statement = (
        insert(table)
        .values(
            scope=limit.scope,
            key_hash=_key_hash(limit.scope, address),
            window_start=now,
            attempts=1,
        )
        .on_conflict_do_update(
            index_elements=[table.c.scope, table.c.key_hash],
            set_={
                "attempts": sa.case((expired, 1), else_=table.c.attempts + 1),
                "window_start": sa.case((expired, now), else_=table.c.window_start),
            },
        )
        .returning(table.c.attempts, table.c.window_start)
    )
    attempts, started = db.execute(statement).one()
    db.commit()
    if attempts <= limit.max_attempts:
        return None
    return _retry_after(limit, started, now)


def purge_expired(db: Session, *, now: datetime, longest_window_seconds: int) -> int:
    """Delete rows whose window has passed. Returns how many."""
    cutoff = now - timedelta(seconds=longest_window_seconds)
    result = db.execute(sa.delete(AuthThrottle).where(AuthThrottle.window_start <= cutoff))
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
