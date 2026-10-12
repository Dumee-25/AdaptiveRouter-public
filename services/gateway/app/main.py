"""Tenax gateway: ASGI entry point (``uvicorn app.main:app``)."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from fastapi import FastAPI

from app.api import health
from app.api.v1 import chat_completions
from app.dev_upstream import DevUpstream
from app.errors import register_exception_handlers
from app.request_id import RequestIdMiddleware
from app.settings import Settings

API_VERSION = "0.1.0"


def _document_error_envelope_only(app: FastAPI) -> None:
    """Drop FastAPI's automatic 422 documentation.

    This gateway never returns 422 or FastAPI's ``{"detail": [...]}`` body:
    validation failures use the 400 error envelope (SPEC.md section 5.8), which
    each route documents itself. Leaving the automatic entry would publish a
    contract the gateway does not honour.
    """
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = generate()
            for path_item in schema.get("paths", {}).values():
                for operation in path_item.values():
                    operation.get("responses", {}).pop("422", None)
            schemas = schema.get("components", {}).get("schemas", {})
            schemas.pop("HTTPValidationError", None)
            schemas.pop("ValidationError", None)
        return app.openapi_schema or {}

    app.openapi = openapi  # type: ignore[method-assign]


def create_app(
    settings: Settings | None = None,
    *,
    upstream_transport: httpx2.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the application.

    ``upstream_transport`` replaces the network transport of the development
    upstream client. It exists so tests can supply canned upstream responses.
    """
    settings = settings or Settings()
    dev_pass_through = settings.app_env == "development"

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )
        client: httpx2.AsyncClient | None = None
        if dev_pass_through:
            client = httpx2.AsyncClient(
                base_url=str(settings.dev_upstream_base_url),
                timeout=httpx2.Timeout(
                    settings.dev_upstream_timeout_seconds,
                    connect=settings.dev_upstream_connect_timeout_seconds,
                ),
                transport=upstream_transport,
            )
            app.state.dev_upstream = DevUpstream(client, settings.dev_upstream_model)
        try:
            yield
        finally:
            if client is not None:
                await client.aclose()

    app = FastAPI(
        title="Tenax Gateway",
        version=API_VERSION,
        description=(
            "Tenax data plane. **Phase 0 build:** only the development-only "
            "`POST /v1/chat/completions` pass-through exists. It has no authentication, "
            "routing or streaming, and Phase 1 replaces it."
        ),
        lifespan=lifespan,
    )
    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    _document_error_envelope_only(app)
    app.include_router(health.router)
    if dev_pass_through:
        app.include_router(chat_completions.router)
    return app


app = create_app()
