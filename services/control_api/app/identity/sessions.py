"""Management-plane sessions (SPEC.md section 11.2).

Signing in creates a random token that goes to the browser in an ``HttpOnly``
cookie. Only its SHA-256 is stored, so a database leak does not leak usable
sessions. The CSRF token for cookie-authenticated changes is *derived* from the
session token rather than stored, so a page that cannot read the (HttpOnly)
cookie cannot produce it.
"""

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import User, UserSession

SESSION_COOKIE = "tenax_session"
CSRF_HEADER = "x-csrf-token"
# last_seen_at is bookkeeping; refreshing it on every request would be a write per read.
_LAST_SEEN_GRANULARITY = timedelta(minutes=1)
_CSRF_KEY = b"tenax-csrf-v1"


def utc(value: datetime) -> datetime:
    """SQLite returns naive timestamps; everything is stored in UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token_for(session_token: str) -> str:
    digest = hmac.new(_CSRF_KEY, session_token.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def csrf_matches(session_token: str, presented: str | None) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(csrf_token_for(session_token), presented)


def create_session(
    db: Session, user_id: UUID, *, now: datetime, ttl_seconds: int
) -> tuple[str, UserSession]:
    token = secrets.token_urlsafe(32)
    row = UserSession(
        user_id=user_id,
        token_hash=hash_token(token),
        created_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
        last_seen_at=now,
    )
    db.add(row)
    db.flush()
    return token, row


def resolve_session(
    db: Session, token: str, *, now: datetime, idle_seconds: int | None = None
) -> tuple[UserSession, User] | None:
    """The live session and its (active) user for a cookie value, or None.

    A session unused for ``idle_seconds`` has ended (its ``last_seen_at`` is kept to the
    minute, which is the precision of the idle timeout).
    """
    row = db.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if row is None or row.revoked_at is not None or utc(row.expires_at) <= now:
        return None
    if idle_seconds is not None and now - utc(row.last_seen_at) > timedelta(seconds=idle_seconds):
        return None
    user = db.get(User, row.user_id)
    if user is None or user.status != "active":
        return None
    if now - utc(row.last_seen_at) >= _LAST_SEEN_GRANULARITY:
        row.last_seen_at = now
    return row, user


def revoke_other_sessions(db: Session, user_id: UUID, *, keep: UUID | None, now: datetime) -> int:
    """End every live session of a person except ``keep``. Returns how many."""
    statement = (
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    if keep is not None:
        statement = statement.where(UserSession.id != keep)
    result = db.execute(statement.execution_options(synchronize_session=False))
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def revoke_session(db: Session, token: str, *, now: datetime) -> bool:
    row = db.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = now
    return True
