"""Runtime configuration, read from environment variables."""

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(frozen=True, extra="ignore")

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:password@postgres:5432/tenax.
    # Required: there is deliberately no default to fall back to.
    database_url: str = Field(min_length=1)
    # libpq connect timeout. It does not cover DNS resolution; readiness has its
    # own hard deadline (app/schema_state.py).
    database_connect_timeout_seconds: int = Field(default=2, ge=1)

    # Defaults to production so nothing development-only runs by accident.
    app_env: Literal["development", "staging", "production"] = "production"
    # Development seed only (app/seed.py): the plaintext key to register. A
    # development placeholder, not a secret; Compose supplies one.
    dev_seed_api_key: str | None = None
    # The gateway's deployment catalog. Only the seed reads it, to check that a
    # policy refers to deployments that exist; the gateway owns its format.
    deployments_file: Path | None = None
