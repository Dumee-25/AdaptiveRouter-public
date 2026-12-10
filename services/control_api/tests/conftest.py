"""Shared fixtures for the management API tests.

The application runs against a real, migrated SQLite database with foreign keys
enforced (so a composite key that would let one tenant reference another's row
fails here, not only on PostgreSQL), a controllable clock and a cheap password
hasher. Each person is an ``Actor`` with a cookie jar of their own, so a test can
be two organizations' administrators at once.
"""

import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event
from tenax_security.vault import (
    CredentialOpener,
    encode_key,
    generate_keypair,
    opener_from_config,
)

from app.connect import ProbeResult, ProbeUnavailable
from app.main import create_app
from app.schema_state import alembic_config
from app.settings import Settings

PASSWORD = "correct horse battery staple"


class FakeClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 10, 13, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **delta: float) -> None:
        self.current += timedelta(**delta)


def _enforce_foreign_keys(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def pragma(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(scope="session")
def migrated_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A database migrated to head once; each test gets a copy instead of re-migrating."""
    path = tmp_path_factory.mktemp("template") / "template.sqlite"
    config = alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path.as_posix()}")
    command.upgrade(config, "head")
    return path


@pytest.fixture
def database_url(tmp_path: Path, migrated_template: Path) -> str:
    path = tmp_path / "control.sqlite"
    shutil.copyfile(migrated_template, path)
    return f"sqlite:///{path.as_posix()}"


@pytest.fixture
def engine(database_url: str) -> Engine:
    created = create_engine(database_url)
    _enforce_foreign_keys(created)
    return created


def production_settings(database_url: str, **overrides: Any) -> Settings:
    """Settings for a hosted environment: real credential keys, no development placeholder."""
    _, public = generate_keypair()
    values: dict[str, Any] = {
        "app_env": "production",
        "dev_encryption_key": None,
        "credential_public_keys": json.dumps({"prod-1": encode_key(public)}),
    }
    return make_settings(database_url, **{**values, **overrides})


def make_settings(database_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": database_url,
        "app_env": "development",
        "argon2_time_cost": 1,
        "argon2_memory_kib": 8,
        "argon2_parallelism": 1,
        "web_origins": "http://web.test",
        "dev_encryption_key": "test-only-placeholder",
        "upstream_allowed_hosts": "mock-llm,host.docker.internal,api.example.com",
    }
    return Settings(**{**values, **overrides})


@pytest.fixture
def settings(database_url: str) -> Settings:
    return make_settings(database_url)


class FakeProber:
    """Stands in for the gateway: answers a probe with whatever the test set up."""

    def __init__(self) -> None:
        self.result = ProbeResult(ok=True, latency_ms=12)
        self.unavailable = False
        self.calls: list[tuple[UUID, UUID]] = []

    def probe(self, *, org_id: UUID, provider_account_id: UUID) -> ProbeResult:
        self.calls.append((org_id, provider_account_id))
        if self.unavailable:
            raise ProbeUnavailable("the gateway did not answer")
        return self.result


@pytest.fixture
def prober() -> FakeProber:
    return FakeProber()


@pytest.fixture
def opener() -> CredentialOpener:
    """The gateway's side of the vault, for checking what was sealed."""
    return opener_from_config(
        private_keys_json=None, dev_secret="test-only-placeholder", allow_dev_key=True
    )


@pytest.fixture
def app(
    engine: Engine, settings: Settings, clock: FakeClock, prober: FakeProber
) -> Iterator[FastAPI]:
    application = create_app(settings, engine=engine, clock=clock, prober=prober)
    # Entering the context runs the lifespan once; actors share what it sets up.
    with TestClient(application):
        yield application


class Actor:
    """One person with their own cookie jar. Changes carry the CSRF token automatically."""

    def __init__(self, app: FastAPI, email: str, password: str = PASSWORD) -> None:
        self.client = TestClient(app, raise_server_exceptions=False, base_url="http://api.test")
        self.email = email
        self.password = password
        self.csrf: str | None = None
        self.user_id: str | None = None

    def signup(self) -> httpx2.Response:
        return self.client.post(
            "/api/v1/auth/signup", json={"email": self.email, "password": self.password}
        )

    def login(self, password: str | None = None) -> httpx2.Response:
        response = self.client.post(
            "/api/v1/auth/login",
            json={"email": self.email, "password": password or self.password},
        )
        if response.status_code == 200:
            body = response.json()
            self.csrf = body["csrf_token"]
            self.user_id = body["user"]["id"]
        return response

    def request(self, method: str, url: str, **kwargs: Any) -> httpx2.Response:
        headers = dict(kwargs.pop("headers", {}))
        if method not in ("GET", "HEAD", "OPTIONS") and self.csrf is not None:
            headers.setdefault("x-csrf-token", self.csrf)
        return self.client.request(method, url, headers=headers, **kwargs)

    def get(self, url: str, **kwargs: Any) -> httpx2.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, json: Any = None, **kwargs: Any) -> httpx2.Response:
        return self.request("POST", url, json=json, **kwargs)

    def patch(self, url: str, json: Any = None, **kwargs: Any) -> httpx2.Response:
        return self.request("PATCH", url, json=json, **kwargs)

    def put(self, url: str, json: Any = None, **kwargs: Any) -> httpx2.Response:
        return self.request("PUT", url, json=json, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx2.Response:
        return self.request("DELETE", url, **kwargs)


class ActorFactory:
    def __init__(self, app: FastAPI) -> None:
        self._app = app

    def __call__(self, email: str, *, password: str = PASSWORD) -> Actor:
        """Sign up and sign in a new person."""
        actor = Actor(self._app, email, password)
        signed_up = actor.signup()
        assert signed_up.status_code == 201, signed_up.text
        logged_in = actor.login()
        assert logged_in.status_code == 200, logged_in.text
        return actor

    def anonymous(self) -> Actor:
        return Actor(self._app, "nobody@example.com")


@pytest.fixture
def people(app: FastAPI) -> ActorFactory:
    return ActorFactory(app)


def create_org(actor: Actor, name: str = "Acme") -> dict[str, Any]:
    response = actor.post("/api/v1/organizations", {"name": name})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def create_project(
    actor: Actor, org_id: str, name: str = "Support", **extra: Any
) -> dict[str, Any]:
    response = actor.post("/api/v1/projects", {"organization_id": org_id, "name": name, **extra})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def add_member(owner: Actor, org_id: str, email: str, role: str) -> dict[str, Any]:
    response = owner.post(f"/api/v1/organizations/{org_id}/members", {"email": email, "role": role})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def error_of(response: httpx2.Response, status: int, code: str) -> dict[str, Any]:
    """Assert a response is the documented error envelope, and return the error."""
    assert response.status_code == status, response.text
    error: dict[str, Any] = response.json()["error"]
    assert error["code"] == code, error
    assert error["request_id"].startswith("req_")
    assert response.headers["x-tenax-request-id"] == error["request_id"]
    return error
