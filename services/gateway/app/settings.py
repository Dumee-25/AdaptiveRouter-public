"""Runtime configuration, read from environment variables.

A setting can also come from a file named after it in ``SECRETS_DIR`` (for example
``/run/secrets/credential_private_keys``), which is how Docker and Kubernetes
secrets are mounted. An environment variable wins over a file. Secrets in files do
not show in ``docker inspect`` or a process's environment (ADR 0035).
"""

import os
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # hide_input_in_errors: a rejected value may be a secret, and must not reach a log.
    model_config = SettingsConfigDict(
        frozen=True,
        extra="ignore",
        hide_input_in_errors=True,
        secrets_dir=os.environ.get("SECRETS_DIR") or None,
    )

    # Where keys, policies and each project's catalog are read (SQLAlchemy URL,
    # postgresql+psycopg://...), and decisions written. Required at startup unless
    # the stores are injected (tests).
    database_url: str | None = None
    # Connections kept open to it. A request holds one at a time, and the off-path
    # recorder holds another, so the pool should cover the requests one process serves
    # at once; past it, up to `database_max_overflow` more are opened for the moment
    # and closed again, which costs a connection setup each (PostgreSQL forks a backend).
    database_pool_size: int = Field(default=20, ge=1, le=200)
    database_max_overflow: int = Field(default=10, ge=0, le=200)
    # Test each connection with a round trip before lending it out. Off by default: it
    # cost about 4 ms a request (a request borrows a connection several times), and
    # without it a PostgreSQL restart is handled the same way, measured in Phase 7: the
    # first statement on a dead connection fails, SQLAlchemy discards the whole pool,
    # and requests meanwhile are refused (retryable 503), never served unrecorded.
    database_pre_ping: bool = False
    # Replace connections older than this, so none outlives a server-side idle limit.
    database_pool_recycle_seconds: int = Field(default=1800, ge=60)
    # How long a project's catalog (accounts, deployments, aliases, sealed credentials,
    # rate cards) is reused before it is read again (ADR 0043). A change made in the
    # console reaches every request within this time; 0 reads it on every request.
    # Keys, policy pointers, evidence and budgets are always read per request.
    catalog_cache_seconds: float = Field(default=2.0, ge=0, le=10)

    # Defaults to production so nothing development-only runs by accident.
    app_env: Literal["development", "staging", "production"] = "production"

    # Provider credentials (SPEC.md section 13.2). The control plane seals them to a
    # public key; this service holds the PRIVATE keys and opens a credential only at
    # the moment it calls the provider. JSON of key id to base64url private key.
    credential_private_keys: str | None = None
    # A development-only placeholder both services derive a keypair from. Refused (a
    # startup error) in every environment but development.
    dev_encryption_key: str | None = None

    # Lets the control API ask this service to verify a provider account (only the
    # gateway can open a credential). Unset, the /internal routes do not exist. Set it
    # to a long random value shared with the control API; it is a bearer token.
    internal_api_token: str | None = Field(default=None, min_length=32)

    # Upstream egress (SPEC.md section 6.4). Comma-separated host names the operator
    # has approved; an organization's provider accounts may only name these. An
    # empty list permits no upstream at all, so a missing setting fails closed.
    upstream_allowed_hosts: str = ""
    # Hosted environments must set this; local development talks plain HTTP.
    upstream_require_https: bool = False
    # Tenax Lab (ADR 0030): the upstream hosts a live benchmark, an evaluation run or the
    # playground may call, a subset of the hosts above. Every Lab call costs what an
    # application's call costs, so the operator opts in host by host. Empty: no live
    # Lab call at all (simulated and replayed runs never call anything).
    lab_live_allowed_hosts: str = ""
    # Live shadow (ADR 0047): the upstream hosts an approved extra call may reach, a
    # subset of the hosts above. Such a call is billed and shows an application's request
    # to another model, so the operator opts in host by host as well. Empty: none is made.
    live_shadow_allowed_hosts: str = ""

    # Timeouts. A deployment's own values override these.
    upstream_connect_timeout_seconds: float = Field(default=3.0, gt=0)
    upstream_first_byte_timeout_seconds: float = Field(default=12.0, gt=0)
    upstream_stream_idle_timeout_seconds: float = Field(default=30.0, gt=0)
    # Overall budget for a non-streaming request (SPEC.md section 9.2: deadline_ms).
    request_deadline_seconds: float = Field(default=25.0, gt=0)
    # Longest a single stream may run (SPEC.md section 17.2: STREAM_MAX_SECONDS).
    stream_max_seconds: float = Field(default=120.0, gt=0)

    # Routing state (policies, quality evidence, output statistics) is read per
    # request. When it cannot be read within this budget the request is refused:
    # a governed request is never served ungoverned. Each of a request's records
    # (opened, budget reserved, attempt written, closed) has the same budget, and a
    # request waits out at most one of them (ADR 0044).
    routing_state_timeout_seconds: float = Field(default=2.0, gt=0)
    # Decisions and usage observations are written off the response path through
    # a bounded queue. When it is full the oldest-first rule is "drop the new
    # item": a slow database must never slow or fail a response.
    decision_queue_size: int = Field(default=1000, ge=1)
    # How long shutdown waits for queued records to be written.
    decision_flush_seconds: float = Field(default=5.0, gt=0)
    # SPEC.md section 5.5: x-tenax-provider and x-tenax-model name the chosen
    # upstream, so they are sent only when this is on. It stands in for a per-project
    # privacy setting, which does not exist yet (the management API has no such field).
    expose_route_details: bool = False

    # Resource limits against hostile or broken peers (SPEC.md section 13.4).
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)
    max_upstream_response_bytes: int = Field(default=4_194_304, ge=1024)

    # --- Phase 4: shared admission state, retries, breakers, budgets -------------------

    # Redis holds the live rate-limit, concurrency and circuit-breaker counters that
    # every gateway instance shares (redis://...). Required at startup unless a client
    # is injected (tests). When it cannot be reached, admission fails closed.
    redis_url: str | None = None
    # How long one Redis call may take before admission gives up (and fails closed).
    redis_timeout_seconds: float = Field(default=0.5, gt=0)

    # Calls in flight at once to a deployment that declares no ceiling of its own
    # (SPEC.md section 6.1: unknown is not unlimited).
    deployment_default_max_concurrency: int = Field(default=64, ge=1)

    # Circuit breakers (SPEC.md section 8.3), per deployment. Within a window of
    # this many seconds, once at least `min_samples` calls have finished and the
    # share that failed reaches `failure_ratio`, the circuit opens for
    # `cooldown_seconds`; then up to `half_open_probes` calls at a time test it.
    circuit_window_seconds: float = Field(default=60.0, gt=0)
    circuit_min_samples: int = Field(default=5, ge=1)
    circuit_failure_ratio: float = Field(default=0.5, gt=0, le=1)
    circuit_cooldown_seconds: float = Field(default=30.0, gt=0)
    circuit_half_open_probes: int = Field(default=1, ge=1)

    # Wait before retrying the same deployment when the upstream gave no
    # Retry-After: this, doubled each time, capped at 2 seconds. Always within the
    # request's deadline.
    retry_backoff_seconds: float = Field(default=0.25, ge=0)

    # A budget reservation, and a concurrency slot, outlive the longest request by
    # this much before they are reclaimed as abandoned (a crashed gateway's).
    reservation_grace_seconds: float = Field(default=60.0, gt=0)
    # How often each instance reconciles expired reservations.
    reconcile_interval_seconds: float = Field(default=30.0, gt=0)

    # --- Phase 7: listeners and shutdown -------------------------------------------------

    # A second listening port for /internal/... (the control plane) and /metrics. When
    # set, those paths are refused on the public port and the internal port serves
    # nothing else but health (ADR 0033). Publish only the public port.
    internal_port: int | None = Field(default=None, ge=1, le=65535)
    # On SIGTERM: stop accepting, let requests in progress finish for this long, then
    # cancel the rest (SPEC.md section 16.4).
    shutdown_grace_seconds: float = Field(default=20.0, gt=0, le=300)

    @property
    def lease_ttl_seconds(self) -> float:
        """How long a request can possibly hold a slot or a reservation."""
        return (
            self.request_deadline_seconds + self.stream_max_seconds + self.reservation_grace_seconds
        )
