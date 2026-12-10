"""Endpoints for the control plane, never for applications.

The control API holds only public keys, so it cannot open a provider credential
and therefore cannot try one. When an administrator asks "does this account work?"
it asks the gateway, which can: it opens the credential for that one account,
makes one free request to the provider (listing its models), and answers with a
verdict in a fixed vocabulary. Nothing from the provider's response is returned.

The routes exist only when ``INTERNAL_API_TOKEN`` is set, are authenticated with
that token (constant-time comparison), and are left out of the public OpenAPI
document. They share the gateway's port, so the token is the boundary: keep this
port off the public internet or route ``/internal`` away at the edge.
"""

import hmac
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ConfigDict
from tenax_security.egress import EgressError, validate_upstream_url

from app.errors import ErrorCode, GatewayError
from app.providers.base import Capabilities, Deployment, ProviderAdapter
from app.providers.credentials import CredentialUnusable, open_credential
from app.routing.accounts import AccountStore
from app.routing.catalog_store import CatalogRules

router = APIRouter(prefix="/internal/v1", include_in_schema=False)


def require_internal_token(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> None:
    configured: str | None = request.app.state.settings.internal_api_token
    scheme, _, presented = (authorization or "").partition(" ")
    if (
        not configured
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(presented.strip().encode(), configured.encode())
    ):
        raise GatewayError(
            ErrorCode.UNAUTHORIZED, "Invalid token.", headers={"WWW-Authenticate": "Bearer"}
        )


InternalOnly = Annotated[None, Depends(require_internal_token)]


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    provider_account_id: UUID


class ProbeResponse(BaseModel):
    ok: bool
    latency_ms: int | None = None
    # ACCOUNT_NOT_FOUND, ENDPOINT_NOT_ALLOWED, CREDENTIAL_UNREADABLE, UNSUPPORTED_PROVIDER_TYPE,
    # or what the provider adapter reports (UPSTREAM_TIMEOUT, UPSTREAM_UNREACHABLE,
    # UPSTREAM_REJECTED_CREDENTIAL, ...). Never a provider body, URL or credential.
    error_code: str | None = None


def _failed(code: str) -> ProbeResponse:
    return ProbeResponse(ok=False, error_code=code)


@router.post("/probe", response_model=ProbeResponse, summary="Verify a provider account")
async def probe_account(body: ProbeRequest, request: Request, _: InternalOnly) -> ProbeResponse:
    state = request.app.state
    accounts: AccountStore = state.account_store
    rules: CatalogRules = state.catalog_rules

    account = await accounts.find_account(body.org_id, body.provider_account_id)
    if account is None:
        return _failed("ACCOUNT_NOT_FOUND")
    adapter: ProviderAdapter | None = state.providers.get(account.provider_type)
    if adapter is None:
        return _failed("UNSUPPORTED_PROVIDER_TYPE")
    try:
        validate_upstream_url(
            account.base_url, allowed_hosts=rules.allowed_hosts, require_https=rules.require_https
        )
    except EgressError:
        return _failed("ENDPOINT_NOT_ALLOWED")

    secret: str | None = None
    if account.sealed_credential is not None:
        try:
            secret = open_credential(
                state.opener,
                org_id=account.org_id,
                provider_account_id=account.provider_account_id,
                sealed=account.sealed_credential,
            )
        except CredentialUnusable:
            return _failed("CREDENTIAL_UNREADABLE")

    target = Deployment(
        alias="verification",
        provider_type=account.provider_type,
        base_url=account.base_url,
        model="",
        capabilities=Capabilities(chat=True),
        connect_timeout_seconds=rules.connect_timeout_seconds,
        first_byte_timeout_seconds=rules.first_byte_timeout_seconds,
        stream_idle_timeout_seconds=rules.stream_idle_timeout_seconds,
        request_deadline_seconds=rules.request_deadline_seconds,
        api_key=secret,
    )
    outcome = await adapter.probe(target)
    return ProbeResponse(
        ok=outcome.ok, latency_ms=outcome.latency_ms, error_code=outcome.error_code
    )
