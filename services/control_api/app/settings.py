"""Runtime configuration, read from environment variables."""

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
