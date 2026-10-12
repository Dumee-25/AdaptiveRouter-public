"""Running one request against one provider and mapping what goes wrong.

There is no retry or fallback here yet: Phase 4 adds them on top of this
function (SPEC.md section 8). One attempt, one deadline, one classified error.
"""

import asyncio
import math

from app.errors import ErrorCode, GatewayError
from app.providers.base import (
    Deployment,
    PreparedRequest,
    ProviderAdapter,
    ProviderError,
    ProviderErrorKind,
    ProviderResponse,
)


async def complete(
    adapter: ProviderAdapter,
    deployment: Deployment,
    prepared: PreparedRequest,
    *,
    deadline_seconds: float,
) -> ProviderResponse:
    """A non-streaming completion within an overall deadline."""
    try:
        async with asyncio.timeout(deadline_seconds):
            return await adapter.complete(prepared, deployment)
    except TimeoutError as exc:
        raise ProviderError(
            ProviderErrorKind.TIMEOUT, detail="request deadline exceeded", retryable=True
        ) from exc


def to_gateway_error(error: ProviderError) -> GatewayError:
    """The client-facing error for a provider failure.

    Messages are fixed text: nothing from the upstream, and nothing about its
    address, ever reaches the client.
    """
    match error.kind:
        case ProviderErrorKind.TIMEOUT:
            return GatewayError(ErrorCode.UPSTREAM_TIMEOUT, "The upstream did not respond in time.")
        case ProviderErrorKind.UNAVAILABLE | ProviderErrorKind.INTERRUPTED:
            headers = (
                {"Retry-After": str(max(1, math.ceil(error.retry_after_seconds)))}
                if error.retry_after_seconds is not None
                else None
            )
            return GatewayError(
                ErrorCode.UPSTREAM_UNAVAILABLE, "The upstream is unavailable.", headers=headers
            )
        case ProviderErrorKind.REJECTED:
            return GatewayError(ErrorCode.UPSTREAM_REJECTED, "The upstream rejected the request.")
        case ProviderErrorKind.INVALID_RESPONSE:
            return GatewayError(
                ErrorCode.UPSTREAM_REJECTED, "The upstream returned an invalid response."
            )
