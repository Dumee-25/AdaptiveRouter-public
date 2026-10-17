"""Tenax gateway: ASGI entry point (``uvicorn app.main:app``)."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from tenax_security.egress import parse_allowed_hosts
from tenax_security.vault import CredentialOpener, opener_from_config

from app.api import health, internal
from app.api.v1 import chat_completions, models
from app.auth.store import KeyStore, SqlKeyStore
from app.errors import register_exception_handlers
from app.providers.openai_compatible import OpenAICompatibleAdapter
from app.request_id import RequestIdMiddleware
from app.request_validation.body_limit import BodySizeLimitMiddleware
from app.routing.accounts import AccountStore, NoAccounts, SqlAccountStore
from app.routing.catalog_store import CatalogRules
from app.routing.recorder import DecisionRecorder, DecisionWriter, SqlDecisionWriter
from app.routing.service import RoutingService
from app.routing.store import RoutingStore, SqlRoutingStore
from app.settings import Settings

API_VERSION = "0.3.0"


def _document_error_envelope_only(app: FastAPI) -> None:
    """Drop FastAPI's automatic 422 documentation.

    This gateway never returns FastAPI's 422 ``{"detail": [...]}`` body:
    validation failures use the 400 error envelope (SPEC.md section 5.8), which
    each route documents itself. Leaving the automatic entry would publish a
    contract the gateway does not honour. A 422 a route declares itself
    (``NO_ELIGIBLE_DEPLOYMENT``) is the gateway's own and is kept.
    """
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = generate()
            for path_item in schema.get("paths", {}).values():
                for operation in path_item.values():
                    responses = operation.get("responses", {})
                    if responses.get("422", {}).get("description") == "Validation Error":
                        responses.pop("422")
            schemas = schema.get("components", {}).get("schemas", {})
            schemas.pop("HTTPValidationError", None)
            schemas.pop("ValidationError", None)
        return app.openapi_schema or {}

    app.openapi = openapi  # type: ignore[method-assign]


def _required(engine: AsyncEngine | None) -> AsyncEngine:
    if engine is None:  # unreachable: an engine is built whenever a store is missing
        raise RuntimeError("no database engine")
    return engine


def create_app(
    settings: Settings | None = None,
    *,
    key_store: KeyStore | None = None,
    routing_store: RoutingStore | None = None,
    decision_writer: DecisionWriter | None = None,
    account_store: AccountStore | None = None,
    opener: CredentialOpener | None = None,
    upstream_transport: httpx2.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the application.

    ``key_store``, ``routing_store``, ``decision_writer``, ``account_store``,
    ``opener`` and ``upstream_transport`` replace the database, the credential
    keys and the network. They exist so tests can supply their own.
    """
    resolved = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )

        # Fail at startup, with a clear message, rather than on the first request:
        # the credential keys are required, and the development placeholder is
        # refused outside development.
        credential_opener = opener or opener_from_config(
            private_keys_json=resolved.credential_private_keys,
            dev_secret=resolved.dev_encryption_key,
            allow_dev_key=resolved.app_env == "development",
        )

        engine: AsyncEngine | None = None
        if key_store is None or routing_store is None or decision_writer is None:
            if not resolved.database_url:
                raise RuntimeError(
                    "DATABASE_URL is required: keys and routing policies are looked up in it."
                )
            engine = create_async_engine(resolved.database_url, pool_pre_ping=True)
        store = key_store or SqlKeyStore(_required(engine))
        rules = CatalogRules(
            allowed_hosts=parse_allowed_hosts(resolved.upstream_allowed_hosts),
            require_https=resolved.upstream_require_https,
            connect_timeout_seconds=resolved.upstream_connect_timeout_seconds,
            first_byte_timeout_seconds=resolved.upstream_first_byte_timeout_seconds,
            stream_idle_timeout_seconds=resolved.upstream_stream_idle_timeout_seconds,
            request_deadline_seconds=resolved.request_deadline_seconds,
        )
        state = routing_store or SqlRoutingStore(_required(engine), rules)
        writer = decision_writer or SqlDecisionWriter(_required(engine))
        accounts = account_store or (
            SqlAccountStore(engine) if engine is not None else NoAccounts()
        )
        recorder = DecisionRecorder(
            writer,
            queue_size=resolved.decision_queue_size,
            flush_seconds=resolved.decision_flush_seconds,
        )
        recorder.start()

        client = httpx2.AsyncClient(
            transport=upstream_transport,
            follow_redirects=False,  # an upstream must never redirect the gateway elsewhere
            limits=httpx2.Limits(max_connections=100, max_keepalive_connections=20),
        )
        adapter = OpenAICompatibleAdapter(
            client, max_response_bytes=resolved.max_upstream_response_bytes
        )

        app.state.settings = resolved
        app.state.opener = credential_opener
        app.state.key_store = store
        app.state.routing_store = state
        app.state.routing = RoutingService(
            state, state_timeout_seconds=resolved.routing_state_timeout_seconds
        )
        app.state.recorder = recorder
        app.state.account_store = accounts
        app.state.catalog_rules = rules
        app.state.providers = {adapter.provider_type: adapter}
        try:
            yield
        finally:
            await client.aclose()
            # Queued decisions are written before the connections they use go away.
            await recorder.aclose()
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="Tenax Gateway",
        version=API_VERSION,
        description=(
            "Tenax data plane: an OpenAI-compatible Chat Completions endpoint. "
            "**Phase 3 build:** authenticated, non-streaming and SSE. `tenax/auto` and "
            "`tenax/<task-class>` are routed by AdaptiveRouter under the project's policy "
            "(or the one named in `x-tenax-policy`), among the model aliases of the key's own "
            "project, which are configured in the control plane; there is one attempt and no "
            "failover yet (Phase 4)."
        ),
        lifespan=lifespan,
    )
    # Added first, so it runs inside the request-id middleware (which is outermost).
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=resolved.max_request_body_bytes)
    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    _document_error_envelope_only(app)
    app.include_router(health.router)
    app.include_router(chat_completions.router)
    app.include_router(models.router)
    if resolved.internal_api_token:  # without a token the control plane routes do not exist
        app.include_router(internal.router)
    return app


app = create_app()
