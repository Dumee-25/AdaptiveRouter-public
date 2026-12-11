"""A virtual key's own limits: requests and tokens per minute, requests at once.

Checked once per request, after authentication and before any routing work, so
a key over its limit costs almost nothing (SPEC.md section 8.3). Tokens are
counted up front at an estimate (input estimate plus the requested
``max_tokens``) and corrected when the request ends, by what it actually used.
"""

import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID

from app.coordination.state import (
    CoordinationUnavailable,
    Coordinator,
    KeyLimits,
    KeyVerdict,
)
from app.errors import ErrorCode, GatewayError

logger = logging.getLogger("tenax.gateway.admission")

_MESSAGES = {
    KeyVerdict.RPM_EXCEEDED: "This API key's request rate limit was reached.",
    KeyVerdict.TPM_EXCEEDED: "This API key's token rate limit was reached.",
    KeyVerdict.CONCURRENCY_EXCEEDED: "This API key has too many requests in progress.",
}


@dataclass(slots=True)
class KeyHold:
    """What a request holds against its key until it ends. Released exactly once."""

    coordinator: Coordinator | None
    key_id: UUID
    lease_id: str | None = None
    tokens_charged: int = 0
    counts_tokens: bool = False
    released: bool = False

    async def release(self, *, tokens_used: int, timeout_seconds: float) -> None:
        if self.released or self.coordinator is None:
            self.released = True
            return
        self.released = True
        try:
            async with asyncio.timeout(timeout_seconds):
                if self.lease_id is not None:
                    await self.coordinator.release_key(self.key_id, self.lease_id)
                if self.counts_tokens:
                    await self.coordinator.adjust_key_tokens(
                        self.key_id, tokens_used - self.tokens_charged
                    )
        except TimeoutError:
            logger.warning("releasing a key's hold timed out; its slot will expire")


async def admit_key(
    coordinator: Coordinator,
    *,
    key_id: UUID,
    limits: KeyLimits,
    tokens: int,
    timeout_seconds: float,
) -> KeyHold:
    """Count the request against its key, or refuse it with ``RATE_LIMITED``.

    When the shared state cannot be reached the request is refused (503): a key's
    limits are never silently lifted.
    """
    if not limits.any:
        return KeyHold(coordinator=None, key_id=key_id)
    try:
        async with asyncio.timeout(timeout_seconds):
            admission = await coordinator.admit_key(key_id, limits, tokens=tokens)
    except (CoordinationUnavailable, TimeoutError) as exc:
        logger.error("key limits unavailable (%s)", type(exc).__name__)
        raise GatewayError(
            ErrorCode.INTERNAL_ERROR,
            "Rate limiting is temporarily unavailable.",
            http_status=503,
            retryable=True,
        ) from exc
    if admission.verdict is not KeyVerdict.ALLOWED:
        raise GatewayError(
            ErrorCode.RATE_LIMITED,
            _MESSAGES[admission.verdict],
            headers={"Retry-After": str(max(1, admission.retry_after_seconds))},
        )
    return KeyHold(
        coordinator=coordinator,
        key_id=key_id,
        lease_id=admission.lease_id,
        tokens_charged=tokens if limits.tpm is not None else 0,
        counts_tokens=limits.tpm is not None,
    )
