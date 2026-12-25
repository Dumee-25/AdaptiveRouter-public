"""Tenax control API: ASGI entry point (``uvicorn app.main:app``).

The management plane (SPEC.md section 11): sign-in, organizations and their
members, projects, and the Connect resources that follow. Every route except
sign-up, sign-in and health needs a session, and every resource is reached
through the organization that owns it.
"""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from sqlalchemy import Engine
from tenax_security.lab_data import LabDataSealer, lab_sealer_from_config
from tenax_security.vault import sealer_from_config

from app.api import health
from app.api.v1 import (
    aliases,
    audit_events,
    auth,
    budgets,
    canaries,
    deployments,
    evaluations,
    insights,
    keys,
    lab,
    live_shadow,
    organizations,
    policies,
    projects,
    providers,
    requests,
)
from app.body_limit import BodySizeLimitMiddleware
from app.connect import UnconfiguredProber, UpstreamProber
from app.db import create_db_engine
from app.errors import register_exception_handlers
from app.gateway_prober import GatewayProber
from app.identity.passwords import PasswordService
from app.lab.gateway import HttpLabGateway, LabGateway, UnconfiguredLabGateway
from app.request_id import RequestIdMiddleware
from app.settings import Settings

API_VERSION = "0.5.0"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _document_error_envelope_only(app: FastAPI) -> None:
    """Drop FastAPI's automatic 422 documentation.

    Validation failures use the 400 error envelope (SPEC.md section 11.2), which
    each route documents itself. Leaving FastAPI's own 422 entry would publish a
    contract this API does not honour.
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


def create_app(
    settings: Settings | None = None,
    *,
    engine: Engine | None = None,
    clock: Callable[[], datetime] | None = None,
    prober: UpstreamProber | None = None,
    lab_gateway: LabGateway | None = None,
) -> FastAPI:
    """Build the application.

    Settings and the engine are resolved at startup, not at import, so the
    OpenAPI document can be generated without a database URL. ``engine``,
    ``clock``, ``prober`` and ``lab_gateway`` let tests supply their own.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )
        resolved = settings or (
            Settings() if engine is None else Settings(database_url=str(engine.url))
        )
        db_engine = engine
        if db_engine is None:
            db_engine = create_db_engine(
                resolved.database_url,
                connect_timeout_seconds=resolved.database_connect_timeout_seconds,
            )
        app.state.engine = db_engine
        app.state.settings = resolved
        app.state.clock = clock or _utc_now
        app.state.passwords = PasswordService(
            time_cost=resolved.argon2_time_cost,
            memory_kib=resolved.argon2_memory_kib,
            parallelism=resolved.argon2_parallelism,
        )
        # Fail at startup, with a clear message, rather than on the first credential.
        app.state.sealer = sealer_from_config(
            public_keys_json=resolved.credential_public_keys,
            active_key_id=resolved.credential_active_key_id,
            dev_secret=resolved.dev_encryption_key,
            allow_dev_key=resolved.app_env == "development",
        )
        gateway_prober: GatewayProber | None = None
        if prober is None and resolved.gateway_internal_url and resolved.internal_api_token:
            gateway_prober = GatewayProber(
                resolved.gateway_internal_url, resolved.internal_api_token
            )
        app.state.prober = prober or gateway_prober or UnconfiguredProber()
        # Tenax Lab: this process seals evaluation items and never opens them (ADR 0031).
        # Without keys, Lab still works; only uploading evaluation items is refused.
        lab_sealer: LabDataSealer | None = None
        if resolved.lab_data_public_keys or resolved.dev_encryption_key:
            lab_sealer = lab_sealer_from_config(
                public_keys_json=resolved.lab_data_public_keys,
                active_key_id=resolved.lab_data_active_key_id,
                dev_secret=resolved.dev_encryption_key,
                allow_dev_key=resolved.app_env == "development",
            )
        app.state.lab_sealer = lab_sealer
        http_lab_gateway: HttpLabGateway | None = None
        if lab_gateway is None and resolved.gateway_internal_url and resolved.internal_api_token:
            http_lab_gateway = HttpLabGateway(
                resolved.gateway_internal_url, resolved.internal_api_token
            )
        app.state.lab_gateway = lab_gateway or http_lab_gateway or UnconfiguredLabGateway()
        try:
            yield
        finally:
            if gateway_prober is not None:
                gateway_prober.close()
            if http_lab_gateway is not None:
                http_lab_gateway.close()
            if engine is None:
                db_engine.dispose()

    app = FastAPI(
        title="Tenax Control API",
        version=API_VERSION,
        description=(
            "Tenax management plane. Sign in with `POST /api/v1/auth/login`; changes made "
            "with the session cookie must send the CSRF token in `x-csrf-token`. A resource "
            "of another organization is reported as not found."
        ),
        lifespan=lifespan,
    )
    # Added first, so they run inside the request-id middleware (which is outermost).
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    _document_error_envelope_only(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(organizations.router)
    app.include_router(projects.router)
    app.include_router(providers.router)
    app.include_router(deployments.router)
    app.include_router(aliases.router)
    app.include_router(policies.router)
    app.include_router(canaries.router)
    app.include_router(keys.router)
    app.include_router(budgets.router)
    app.include_router(audit_events.router)
    app.include_router(insights.router)
    app.include_router(live_shadow.router)
    app.include_router(requests.router)
    app.include_router(lab.router)
    app.include_router(evaluations.router)
    return app


app = create_app()
