"""Verifying a provider account by asking the gateway (SPEC.md sections 6.4 and 13.2).

This service holds only public keys, so it can seal a credential and never open
one. To find out whether a credential works, the gateway (which holds the private
key) opens it for that one account, makes one free request to the provider and
answers with a verdict. This is the client for that call.

What comes back is a verdict in a fixed vocabulary. Whatever the gateway says, an
error code is kept only if it looks like one, so nothing free-form is ever stored
or shown from the other side of this call.
"""

import logging
import re
from uuid import UUID

import httpx2

from app.connect import ProbeResult, ProbeUnavailable

logger = logging.getLogger("tenax.control_api.gateway_prober")

PROBE_PATH = "/internal/v1/probe"
# The gateway's own upstream timeouts are a few seconds; this covers them with room to spare.
DEFAULT_TIMEOUT_SECONDS = 30.0

_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


class GatewayProber:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        client: httpx2.Client | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._url = base_url.rstrip("/") + PROBE_PATH
        self._token = token
        self._timeout = timeout_seconds
        self._owns_client = client is None
        # No redirects: a request carrying the token must go where it was sent, and nowhere else.
        self._client = client or httpx2.Client(follow_redirects=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def probe(self, *, org_id: UUID, provider_account_id: UUID) -> ProbeResult:
        try:
            response = self._client.post(
                self._url,
                json={"org_id": str(org_id), "provider_account_id": str(provider_account_id)},
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=self._timeout,
            )
        except httpx2.HTTPError as exc:
            logger.warning(
                "the gateway did not answer a verification request (%s)", type(exc).__name__
            )
            raise ProbeUnavailable("the gateway did not answer") from exc

        if response.status_code != 200:
            logger.warning("the gateway refused a verification request (%d)", response.status_code)
            raise ProbeUnavailable("the gateway could not verify the account")
        try:
            body = response.json()
            ok = body["ok"]
            latency = body.get("latency_ms")
            code = body.get("error_code")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProbeUnavailable("the gateway sent an answer that cannot be read") from exc
        if not isinstance(ok, bool):
            raise ProbeUnavailable("the gateway sent an answer that cannot be read")

        latency_ms = latency if isinstance(latency, int) and not isinstance(latency, bool) else None
        if ok:
            return ProbeResult(ok=True, latency_ms=latency_ms)
        error_code = code if isinstance(code, str) and _CODE.fullmatch(code) else "UPSTREAM_ERROR"
        return ProbeResult(ok=False, latency_ms=latency_ms, error_code=error_code)
