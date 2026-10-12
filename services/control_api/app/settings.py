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

    # --- management-plane sign-in (SPEC.md section 11.2) ------------------------------------
    # Browser origins allowed to make cookie-authenticated changes (comma separated).
    # The web app's server relays the browser's Origin header; a request that carries
    # another one is refused, in addition to the CSRF token check.
    web_origins: str = "http://127.0.0.1:13000,http://localhost:13000"
    session_ttl_seconds: int = Field(default=12 * 3600, ge=60)
    # Whether anyone may create an account. On by default in development only.
    signup_enabled: bool | None = None
    # The Secure cookie attribute. On everywhere except development.
    secure_cookies: bool | None = None
    password_min_length: int = Field(default=12, ge=8)
    # After this many consecutive failures an account refuses sign-in for a while.
    login_max_failures: int = Field(default=10, ge=1)
    login_lock_seconds: int = Field(default=900, ge=1)
    # argon2id cost (the library's recommended low-memory profile). Tests lower it.
    argon2_time_cost: int = Field(default=3, ge=1)
    argon2_memory_kib: int = Field(default=65536, ge=8)
    argon2_parallelism: int = Field(default=4, ge=1)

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
