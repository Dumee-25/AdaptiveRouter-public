"""DEVELOPMENT-ONLY pass-through to one configured upstream.

This is Phase 0 scaffolding, not the gateway hot path. It exists so the stack
has a real request flowing gateway -> HTTP -> upstream before auth, routing and
provider adapters exist. Phase 1 replaces it with project-bound keys, alias
resolution, the provider contract (``providers/``) and the execution
coordinator (``execution/``), and this module is deleted.

What it does not do, on purpose: authenticate, route, retry, fall back, stream,
meter or enforce budgets. It connects only to ``DEV_UPSTREAM_BASE_URL``, which
is operator configuration; no request field can influence the destination.
"""

import logging

import httpx2
from pydantic import ValidationError

from app.api.v1.schemas import ChatCompletionRequest, ChatCompletionResponse
from app.errors import ErrorCode, GatewayError

logger = logging.getLogger("tenax.gateway.dev_upstream")

# Readiness waits at most this long for the upstream (this bounds DNS and
# connect). The web console's health timeout
# (apps/web/src/lib/service-status.ts) is deliberately longer.
_READY_TIMEOUT_SECONDS = 2.0


class DevUpstream:
    def __init__(self, client: httpx2.AsyncClient, upstream_model: str) -> None:
        self._client = client
        self._upstream_model = upstream_model

    async def chat_completion(self, request: ChatCompletionRequest) -> ChatCompletionResponse:
        payload = request.model_dump(exclude_none=True)
        payload["model"] = self._upstream_model
        try:
            response = await self._client.post("/v1/chat/completions", json=payload)
        except httpx2.TimeoutException as exc:
            logger.warning("upstream timed out (%s)", type(exc).__name__)
            raise GatewayError(
                ErrorCode.UPSTREAM_TIMEOUT, "The upstream did not respond in time."
            ) from exc
        except httpx2.TransportError as exc:
            logger.warning("upstream unreachable (%s)", type(exc).__name__)
            raise GatewayError(
                ErrorCode.UPSTREAM_UNAVAILABLE, "The upstream is unavailable."
            ) from exc

        # Only the status code is logged. Upstream bodies can echo request content.
        if response.status_code == 429 or response.status_code >= 500:
            logger.warning("upstream returned %s", response.status_code)
            raise GatewayError(ErrorCode.UPSTREAM_UNAVAILABLE, "The upstream is unavailable.")
        if response.status_code >= 400:
            logger.warning("upstream rejected the request with %s", response.status_code)
            raise GatewayError(ErrorCode.UPSTREAM_REJECTED, "The upstream rejected the request.")

        try:
            return ChatCompletionResponse.model_validate_json(response.content)
        except ValidationError as exc:
            logger.warning("upstream returned an invalid chat completion")
            raise GatewayError(
                ErrorCode.UPSTREAM_REJECTED, "The upstream returned an invalid response."
            ) from exc

    async def is_ready(self) -> bool:
        try:
            response = await self._client.get("/health/ready", timeout=_READY_TIMEOUT_SECONDS)
        except httpx2.HTTPError:
            return False
        return response.status_code == 200
