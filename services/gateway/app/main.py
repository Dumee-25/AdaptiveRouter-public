"""Tenax gateway: ASGI entry point (``uvicorn app.main:app``)."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx2
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from tenax_security.egress import parse_allowed_hosts
from tenax_security.vault import CredentialOpener, opener_from_config

from app import database
from app.api import health, internal, lab, metrics
from app.api.v1 import chat_completions, models
from app.auth.store import KeyStore, SqlKeyStore
from app.coordination.state import CircuitSettings, RedisCoordinator
from app.errors import register_exception_handlers
from app.execution.attempts import Services
from app.lab.execute import LabExecutor
from app.listeners import ListenerSeparationMiddleware
from app.metering.ledger import Ledger, SqlLedger
from app.metrics import GatewayMetrics
from app.providers.anthropic import AnthropicAdapter
from app.providers.openai_compatible import OpenAICompatibleAdapter
from app.request_id import RequestIdMiddleware
from app.request_validation.body_limit import BodySizeLimitMiddleware
from app.routing.accounts import AccountStore, NoAccounts, SqlAccountStore
from app.routing.catalog_store import CatalogRules
from app.routing.live_shadow import LiveShadow, LiveShadowStore, SqlLiveShadowStore
from app.routing.recorder import DecisionRecorder, DecisionWriter, SqlDecisionWriter
from app.routing.service import RoutingService
from app.routing.store import RoutingStore, SqlRoutingStore
from app.settings import Settings

API_VERSION = "0.8.0"

logger = logging.getLogger("tenax.gateway")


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


def database_engine(url: str, settings: Settings) -> AsyncEngine:
    """The gateway's one connection pool, sized and tested as the settings say, whose
    connections give up on a cancelled query at once (ADR 0044)."""
    return create_async_engine(
        url,
        connect_args=database.connect_args(url),
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_pre_ping=settings.database_pre_ping,
        pool_recycle=settings.database_pool_recycle_seconds,
        # The connection given back last is lent first, so the ones in use are few and
        # keep the statements they have prepared.
        pool_use_lifo=True,
    )


def _required(engine: AsyncEngine | None) -> AsyncEngine:
    if engine is None:  # unreachable: an engine is built whenever a store is missing
        raise RuntimeError("no database engine")
    return engine


async def _reconcile(ledger: Ledger, *, interval_seconds: float) -> None:
    """Charge budget reservations their holder never settled (a crashed gateway's).

    Every instance runs this; the settlement is conditional, so two instances never
    charge the same reservation twice.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await ledger.expire_reservations(datetime.now(UTC))
        except Exception as exc:  # the next round tries again
            logger.warning("reconciling expired reservations failed (%s)", type(exc).__name__)


def _dropped(app: FastAPI) -> int:
    recorder: DecisionRecorder | None = getattr(app.state, "recorder", None)
    return recorder.dropped if recorder is not None else 0


def create_app(
    settings: Settings | None = None,
    *,
    key_store: KeyStore | None = None,
    routing_store: RoutingStore | None = None,
    decision_writer: DecisionWriter | None = None,
    account_store: AccountStore | None = None,
    opener: CredentialOpener | None = None,
    upstream_transport: httpx2.AsyncBaseTransport | None = None,
    redis_client: Redis | None = None,
    ledger: Ledger | None = None,
    live_shadow_store: LiveShadowStore | None = None,
) -> FastAPI:
    """Build the application.

    ``key_store``, ``routing_store``, ``decision_writer``, ``account_store``,
    ``opener``, ``upstream_transport``, ``redis_client``, ``ledger`` and
    ``live_shadow_store`` replace the database, the credential keys, the network and
    Redis. They exist so tests can supply their own.
    """
    resolved = settings or Settings()
    gateway_metrics = GatewayMetrics()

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
        given = (key_store, routing_store, decision_writer, ledger, live_shadow_store)
        if any(replacement is None for replacement in given):
            if not resolved.database_url:
                raise RuntimeError(
                    "DATABASE_URL is required: keys and routing policies are looked up in it."
                )
            engine = database_engine(resolved.database_url, resolved)
        store = key_store or SqlKeyStore(_required(engine))
        rules = CatalogRules(
            allowed_hosts=parse_allowed_hosts(resolved.upstream_allowed_hosts),
            require_https=resolved.upstream_require_https,
            connect_timeout_seconds=resolved.upstream_connect_timeout_seconds,
            first_byte_timeout_seconds=resolved.upstream_first_byte_timeout_seconds,
            stream_idle_timeout_seconds=resolved.upstream_stream_idle_timeout_seconds,
            request_deadline_seconds=resolved.request_deadline_seconds,
        )
        state = routing_store or SqlRoutingStore(
            _required(engine), rules, catalog_ttl_seconds=resolved.catalog_cache_seconds
        )
        writer = decision_writer or SqlDecisionWriter(_required(engine))
        metering = ledger or SqlLedger(_required(engine))

        # Shared admission state (rate limits, concurrency, circuit breakers).
        if redis_client is None and not resolved.redis_url:
            raise RuntimeError(
                "REDIS_URL is required: rate limits, concurrency and circuit breakers live in it."
            )
        redis = redis_client or Redis.from_url(
            resolved.redis_url or "",
            socket_timeout=resolved.redis_timeout_seconds,
            socket_connect_timeout=resolved.redis_timeout_seconds,
        )
        coordinator = RedisCoordinator(
            redis,
            circuit=CircuitSettings(
                window_seconds=resolved.circuit_window_seconds,
                min_samples=resolved.circuit_min_samples,
                failure_ratio=resolved.circuit_failure_ratio,
                cooldown_seconds=resolved.circuit_cooldown_seconds,
                half_open_probes=resolved.circuit_half_open_probes,
            ),
            lease_ttl_seconds=resolved.lease_ttl_seconds,
        )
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
        adapters = (
            OpenAICompatibleAdapter(
                client, max_response_bytes=resolved.max_upstream_response_bytes
            ),
            AnthropicAdapter(client, max_response_bytes=resolved.max_upstream_response_bytes),
        )

        app.state.settings = resolved
        app.state.opener = credential_opener
        app.state.key_store = store
        app.state.routing_store = state
        app.state.routing = RoutingService(
            state,
            state_timeout_seconds=resolved.routing_state_timeout_seconds,
            coordinator=coordinator,
            coordination_timeout_seconds=resolved.redis_timeout_seconds,
        )
        app.state.recorder = recorder
        app.state.account_store = accounts
        app.state.catalog_rules = rules
        app.state.providers = {adapter.provider_type: adapter for adapter in adapters}
        app.state.coordinator = coordinator
        app.state.ledger = metering
        app.state.attempt_services = Services(
            coordinator=coordinator,
            ledger=metering,
            opener=credential_opener,
            default_max_concurrency=resolved.deployment_default_max_concurrency,
            lease_ttl_seconds=resolved.lease_ttl_seconds,
            state_timeout_seconds=resolved.routing_state_timeout_seconds,
            metrics=gateway_metrics,
        )
        app.state.lab_executor = LabExecutor(
            routing=app.state.routing,
            services=app.state.attempt_services,
            ledger=metering,
            providers=app.state.providers,
            # Lab may only reach hosts that are on both lists.
            lab_hosts=parse_allowed_hosts(resolved.lab_live_allowed_hosts) & rules.allowed_hosts,
            backoff_seconds=resolved.retry_backoff_seconds,
            stream_max_seconds=resolved.stream_max_seconds,
            state_timeout_seconds=resolved.routing_state_timeout_seconds,
        )
        live_shadow = LiveShadow(
            store=live_shadow_store or SqlLiveShadowStore(_required(engine)),
            services=app.state.attempt_services,
            ledger=metering,
            providers=app.state.providers,
            allowed_hosts=parse_allowed_hosts(resolved.live_shadow_allowed_hosts)
            & rules.allowed_hosts,
            stream_max_seconds=resolved.stream_max_seconds,
            state_timeout_seconds=resolved.routing_state_timeout_seconds,
            metrics=gateway_metrics,
        )
        live_shadow.start()
        app.state.live_shadow = live_shadow
        reconciler = asyncio.create_task(
            _reconcile(metering, interval_seconds=resolved.reconcile_interval_seconds)
        )
        try:
            yield
        finally:
            reconciler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reconciler
            await live_shadow.aclose()
            await client.aclose()
            # Queued decisions are written before the connections they use go away.
            await recorder.aclose()
            if redis_client is None:
                await redis.aclose()
            if engine is not None:
                await engine.dispose()

    # The interactive API pages load scripts from a CDN; outside development only the
    # machine-readable document is served.
    interactive_docs = resolved.app_env == "development"
    app = FastAPI(
        title="Tenax Gateway",
        docs_url="/docs" if interactive_docs else None,
        redoc_url="/redoc" if interactive_docs else None,
        version=API_VERSION,
        description=(
            "Tenax data plane: an OpenAI-compatible Chat Completions endpoint. "
            "Authenticated, non-streaming and SSE. `tenax/auto` and "
            "`tenax/<task-class>` are routed by AdaptiveRouter under the project's policy "
            "(or the one named in `x-tenax-policy`), among the model aliases of the key's own "
            "project, which are configured in the control plane. Upstreams are OpenAI-style "
            "or Anthropic Messages. Transient failures are retried within the policy's "
            "attempt limit and deadline, and fall back to another eligible alias before the "
            "first streamed byte, never after. Keys may carry request, token and concurrency "
            "limits; projects may carry daily and monthly budgets with atomic reservations; "
            "deployments have circuit breakers and concurrency ceilings."
        ),
        lifespan=lifespan,
    )
    app.state.metrics = gateway_metrics
    gateway_metrics.watch_dropped(lambda: _dropped(app))
    # Added first, so they run inside the request-id middleware (which is outermost).
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=resolved.max_request_body_bytes)
    app.add_middleware(ListenerSeparationMiddleware, internal_port=resolved.internal_port)
    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    _document_error_envelope_only(app)
    app.include_router(health.router)
    app.include_router(chat_completions.router)
    app.include_router(models.router)
    app.include_router(metrics.router)
    if resolved.internal_api_token:  # without a token the control plane routes do not exist
        app.include_router(internal.router)
        app.include_router(lab.router)
    return app


app = create_app()
