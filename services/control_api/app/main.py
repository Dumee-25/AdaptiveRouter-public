"""Tenax control API: ASGI entry point (``uvicorn app.main:app``).

Phase 0 has health endpoints only. The management API (``/api/v1/...``,
SPEC.md section 11) arrives with the phases that back it with real tables.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import Engine

from app.api import health
from app.db import create_db_engine
from app.settings import Settings

API_VERSION = "0.1.0"


def create_app(settings: Settings | None = None, *, engine: Engine | None = None) -> FastAPI:
    """Build the application.

    Settings and the engine are resolved at startup, not at import, so the
    OpenAPI document can be generated without a database URL. ``engine`` lets
    tests supply their own.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )
        db_engine = engine
        if db_engine is None:
            resolved = settings or Settings()  # DATABASE_URL is required, from the environment
            db_engine = create_db_engine(
                resolved.database_url,
                connect_timeout_seconds=resolved.database_connect_timeout_seconds,
            )
        app.state.engine = db_engine
        try:
            yield
        finally:
            if engine is None:
                db_engine.dispose()

    app = FastAPI(
        title="Tenax Control API",
        version=API_VERSION,
        description=(
            "Tenax management plane. **Phase 0 build:** health endpoints only; "
            "the management API arrives in later phases."
        ),
        lifespan=lifespan,
    )
    app.include_router(health.router)
    return app


app = create_app()
