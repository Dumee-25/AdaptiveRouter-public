"""Runtime configuration, read from environment variables.

A setting can also come from a file named after it in ``SECRETS_DIR`` (for example
``/run/secrets/internal_api_token``), which is how Docker and Kubernetes secrets are
mounted. An environment variable wins over a file (ADR 0035).
"""

import os
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # hide_input_in_errors: a rejected value may be a secret, and must not reach a log.
    model_config = SettingsConfigDict(
        frozen=True,
        extra="ignore",
        hide_input_in_errors=True,
        secrets_dir=os.environ.get("SECRETS_DIR") or None,
    )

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
    # Development seed only: who may sign in to the seeded organization, and the
    # credential the mock upstream expects. Placeholders, not secrets; Compose supplies them.
    dev_admin_email: str | None = None
    dev_admin_password: str | None = None
    dev_mock_provider_key: str | None = None

    # --- management-plane sign-in (SPEC.md section 11.2) ------------------------------------
    # Browser origins allowed to make cookie-authenticated changes (comma separated).
    # The web app's server relays the browser's Origin header; a request that carries
    # another one is refused, in addition to the CSRF token check.
    web_origins: str = "http://127.0.0.1:13000,http://localhost:13000"
    session_ttl_seconds: int = Field(default=12 * 3600, ge=60)
    # A session nobody has used for this long ends, whatever its expiry (ADR 0036).
    session_idle_seconds: int = Field(default=2 * 3600, ge=60)
    # Whether anyone may create an account. On by default in development only.
    signup_enabled: bool | None = None
    # The Secure cookie attribute. On everywhere except development.
    secure_cookies: bool | None = None
    password_min_length: int = Field(default=12, ge=8)
    # After this many consecutive failures an account refuses sign-in for a while.
    login_max_failures: int = Field(default=10, ge=1)
    login_lock_seconds: int = Field(default=900, ge=1)
    # Per client address, whatever the account (ADR 0036): sign-in attempts per window,
    # and sign-ups per window. Over the limit the answer is 429 with Retry-After.
    login_ip_max_attempts: int = Field(default=30, ge=1)
    login_ip_window_seconds: int = Field(default=300, ge=1)
    signup_ip_max_attempts: int = Field(default=10, ge=1)
    signup_ip_window_seconds: int = Field(default=3600, ge=1)
    # Whose address is it? By default the connection's peer. Behind the console (whose
    # server relays the browser's address in x-tenax-client-ip) set this to true, and
    # make sure nothing else can reach this service: the header is believed as sent.
    trust_client_ip_header: bool = False
    # argon2id cost (the library's recommended low-memory profile). Tests lower it.
    argon2_time_cost: int = Field(default=3, ge=1)
    argon2_memory_kib: int = Field(default=65536, ge=8)
    argon2_parallelism: int = Field(default=4, ge=1)

    # --- provider credentials (SPEC.md section 13.2) ----------------------------------------
    # This service holds only PUBLIC keys: it can seal a credential and never open one.
    # JSON of key id to base64url public key, and which id seals new credentials.
    credential_public_keys: str | None = None
    credential_active_key_id: str | None = None
    # A development-only placeholder both services derive a keypair from. Refused
    # (a startup error) in every environment but development.
    dev_encryption_key: str | None = None

    # --- upstream egress (SPEC.md sections 6.4, 13.4) -----------------------------------------
    # The hosts the operator has approved. Administrators choose among them and can
    # never add one. An empty list permits nothing.
    upstream_allowed_hosts: str = ""
    upstream_require_https: bool = False

    # --- the gateway, which alone holds the credential keys -----------------------------------
    # Verifying a provider needs its credential, so the gateway does it. These name
    # it and authenticate this service to it (never exposed to browsers).
    gateway_internal_url: str | None = None
    # A bearer token shared with the gateway; long and random, never shown to a browser.
    internal_api_token: str | None = Field(default=None, min_length=32)

    # --- retention (python -m app.retention, ADR 0039) ----------------------------------------
    # Request traces (the ledger, decisions, attempts, usage, cost) older than this are
    # deleted. At least 35 days, so a month's budget period can be rebuilt from its rows.
    retention_trace_days: int = Field(default=90, ge=35)
    # Ended sessions, this long after they ended.
    retention_session_days: int = Field(default=30, ge=1)
    # Audit events: kept for ever unless set (then at least a year).
    retention_audit_days: int | None = Field(default=None, ge=365)

    # --- the migrate job (python -m app.db_roles) ------------------------------------------
    # The gateway's database role (tenax_gateway, migration 0010) gets this password, so
    # the gateway connects with only the grants it needs (ADR 0032). Unset: the role
    # stays NOLOGIN.
    gateway_database_password: SecretStr | None = Field(default=None, min_length=16)

    # --- Tenax Lab (ADRs 0030, 0031) ------------------------------------------------------------
    # Evaluation items are sealed to these PUBLIC keys (JSON of key id to base64url key);
    # only the Lab worker, which holds LAB_DATA_PRIVATE_KEYS, can open them. In development
    # both derive from DEV_ENCRYPTION_KEY.
    lab_data_public_keys: str | None = None
    lab_data_active_key_id: str | None = None
    # The worker only. Never give these to the API process.
    lab_data_private_keys: str | None = None
    # The worker's loop: how often it looks for queued runs, and when a running run
    # whose heartbeat stopped is declared lost.
    lab_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    lab_stale_after_seconds: int = Field(default=120, ge=10)
    # How often the worker checks the guardrails of running policy canaries (ADR 0046).
    # Well under two minutes: the gateway stops serving a candidate whose guardrails
    # were last checked longer ago than that.
    canary_check_seconds: float = Field(default=10.0, gt=0, le=60)
    # Where the worker touches a file on every loop; its health check reads the age. It
    # holds a timestamp and nothing else (Compose mounts /tmp as the worker's tmpfs).
    lab_heartbeat_file: str = "/tmp/tenax-lab-worker.heartbeat"  # noqa: S108

    @property
    def signup_allowed(self) -> bool:
        if self.signup_enabled is not None:
            return self.signup_enabled
        return self.app_env == "development"

    @property
    def cookies_secure(self) -> bool:
        if self.secure_cookies is not None:
            return self.secure_cookies
        return self.app_env != "development"

    @property
    def allowed_origins(self) -> frozenset[str]:
        return frozenset(o.strip().rstrip("/") for o in self.web_origins.split(",") if o.strip())
