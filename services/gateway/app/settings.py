"""Runtime configuration, read from environment variables."""

from pathlib import Path

from pydantic import Field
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

    # Routing state (policies, quality evidence, output statistics) is read per
    # request. When it cannot be read within this budget the request is refused:
    # a governed request is never served ungoverned.
    routing_state_timeout_seconds: float = Field(default=2.0, gt=0)
    # Decisions and usage observations are written off the response path through
    # a bounded queue. When it is full the oldest-first rule is "drop the new
    # item": a slow database must never slow or fail a response.
    decision_queue_size: int = Field(default=1000, ge=1)
    # How long shutdown waits for queued records to be written.
    decision_flush_seconds: float = Field(default=5.0, gt=0)
    # SPEC.md section 5.5: x-tenax-provider and x-tenax-model name the chosen
    # upstream, so they are sent only when this is on. It stands in for a project
    # privacy setting, which arrives with the management API (Phase 3).
    expose_route_details: bool = False

    # Resource limits against hostile or broken peers (SPEC.md section 13.4).
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)
    max_upstream_response_bytes: int = Field(default=4_194_304, ge=1024)
