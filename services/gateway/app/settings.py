"""Runtime configuration, read from environment variables."""

from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(frozen=True, extra="ignore")

    # Where virtual keys are looked up (SQLAlchemy URL, postgresql+psycopg://...).
    # Required at startup unless a key store is injected (tests).
    database_url: str | None = None

    # The deployment catalog: which upstreams exist and what each supports.
    # Phase 1 uses a file. Phase 3 replaces it with the managed catalog.
    deployments_file: Path = Path("/etc/tenax/deployments.json")

    # Upstream egress (SPEC.md section 6.4). Comma-separated host names. An
    # empty list permits no upstream at all, so a missing setting fails closed.
    upstream_allowed_hosts: str = ""
    # Hosted environments must set this; local development talks plain HTTP.
    upstream_require_https: bool = False

    # Timeouts. The per-deployment values in the catalog override these three.
    upstream_connect_timeout_seconds: float = Field(default=3.0, gt=0)
    upstream_first_byte_timeout_seconds: float = Field(default=12.0, gt=0)
    upstream_stream_idle_timeout_seconds: float = Field(default=30.0, gt=0)
    # Overall budget for a non-streaming request (SPEC.md section 9.2: deadline_ms).
    request_deadline_seconds: float = Field(default=25.0, gt=0)
    # Longest a single stream may run (SPEC.md section 17.2: STREAM_MAX_SECONDS).
    stream_max_seconds: float = Field(default=120.0, gt=0)

    # Resource limits against hostile or broken peers (SPEC.md section 13.4).
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)
    max_upstream_response_bytes: int = Field(default=4_194_304, ge=1024)

    # TRANSITIONAL: used only by the Phase 0 development pass-through
    # (app/dev_upstream.py), which the next commit removes.
    app_env: Literal["development", "staging", "production"] = "development"
    dev_upstream_base_url: AnyHttpUrl = AnyHttpUrl("http://mock-llm:8090")
    dev_upstream_model: str = "mock-llm-1"
    dev_upstream_connect_timeout_seconds: float = Field(default=2.0, gt=0)
    dev_upstream_timeout_seconds: float = Field(default=30.0, gt=0)
