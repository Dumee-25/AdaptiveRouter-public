"""Authenticating a request: Bearer virtual key -> project context.

Every failure to authenticate looks the same to the caller (unknown, revoked and
expired keys all give the same message), so a response never confirms that a key
once existed.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from tenax_security.virtual_keys import hash_key, is_valid_key_format

from app.auth.store import KeyRecord, KeyStore
from app.coordination.state import KeyLimits
from app.errors import ErrorCode, GatewayError

logger = logging.getLogger("tenax.gateway.auth")

INFERENCE_SCOPE = "inference"
STORE_TIMEOUT_SECONDS = 2.0

# auto_error=False: a missing header is reported in the gateway's own envelope.
bearer_scheme = HTTPBearer(
    auto_error=False, description="A Tenax virtual API key: `tx_<live|test>_...`."
)


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Who is calling, resolved from the key."""

    key_id: UUID
    key_prefix: str
    org_id: UUID
    project_id: UUID
    environment: str
    task_classes: tuple[str, ...]
    # The key's own limits (Phase 4); enforced in the request handler.
    limits: KeyLimits = field(default_factory=KeyLimits)


def _unauthorized(message: str = "Invalid API key.") -> GatewayError:
    return GatewayError(ErrorCode.UNAUTHORIZED, message, headers={"WWW-Authenticate": "Bearer"})


def check_key(record: KeyRecord | None, *, now: datetime) -> AuthContext:
    """Turn a looked-up key into a context, or raise the right error."""
    if record is None or record.revoked_at is not None:
        raise _unauthorized()
    if record.expires_at is not None and record.expires_at <= now:
        raise _unauthorized()
    if record.org_status != "active":
        raise GatewayError(ErrorCode.FORBIDDEN, "This organization is not active.")
    if INFERENCE_SCOPE not in record.scopes:
        raise GatewayError(ErrorCode.FORBIDDEN, "This key is not permitted to call inference.")
    return AuthContext(
        key_id=record.key_id,
        key_prefix=record.key_prefix,
        org_id=record.org_id,
        project_id=record.project_id,
        environment=record.environment,
        task_classes=record.task_classes,
        limits=KeyLimits(
            rpm=record.rate_limit_rpm,
            tpm=record.rate_limit_tpm,
            max_concurrent=record.max_concurrent_requests,
        ),
    )


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> AuthContext:
    if credentials is None:
        raise _unauthorized(
            "Missing API key. Send 'Authorization: Bearer <your Tenax virtual key>'."
        )
    token = credentials.credentials
    if not is_valid_key_format(token):
        raise _unauthorized()

    store: KeyStore = request.app.state.key_store
    try:
        async with asyncio.timeout(STORE_TIMEOUT_SECONDS):
            record = await store.find(hash_key(token))
    except Exception as exc:
        # Fail closed: when keys cannot be checked, nothing is let through.
        logger.error("key lookup failed (%s)", type(exc).__name__)
        raise GatewayError(
            ErrorCode.INTERNAL_ERROR,
            "Authentication is temporarily unavailable.",
            http_status=503,
            retryable=True,
        ) from exc

    context = check_key(record, now=datetime.now(UTC))
    # For the key list's "last used". Never waits, never fails the request.
    request.app.state.recorder.note_key_use(context.key_id)
    return context
