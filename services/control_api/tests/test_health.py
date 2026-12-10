"""Readiness logic against SQLite, which needs no server.

The Postgres path (psycopg, the migrate job, real migrations) is covered by the
Compose smoke test (``uv run scripts/tasks.py smoke``).
"""

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text

from app.main import create_app
from app.schema_state import expected_head, readiness_checks
from app.settings import Settings


def _sqlite(path: Path) -> Engine:
    return create_engine(f"sqlite:///{path.as_posix()}")


def _stamp(engine: Engine, revision: str) -> None:
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        connection.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
            {"revision": revision},
        )


@pytest.fixture
def started() -> Iterator[list[TestClient]]:
    clients: list[TestClient] = []
    yield clients
    for client in clients:
        client.__exit__(None, None, None)


def _client(engine: Engine, started: list[TestClient]) -> TestClient:
    settings = Settings(
        database_url=str(engine.url), app_env="development", dev_encryption_key="test-placeholder"
    )
    client = TestClient(create_app(settings, engine=engine), raise_server_exceptions=False)
    client.__enter__()
    started.append(client)
    return client


def test_live_does_not_need_the_database(tmp_path: Path, started: list[TestClient]) -> None:
    unreachable = _sqlite(tmp_path / "missing-dir" / "db.sqlite")

    response = _client(unreachable, started).get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"service": "control-api", "status": "ok"}


def test_ready_when_migrated_to_head(tmp_path: Path, started: list[TestClient]) -> None:
    engine = _sqlite(tmp_path / "db.sqlite")
    _stamp(engine, expected_head())

    response = _client(engine, started).get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "service": "control-api",
        "status": "ok",
        "checks": {"database": "ok", "migrations": "ok"},
    }


def test_not_ready_when_never_migrated(tmp_path: Path, started: list[TestClient]) -> None:
    engine = _sqlite(tmp_path / "db.sqlite")

    response = _client(engine, started).get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "ok", "migrations": "pending"}


def test_not_ready_when_behind_head(tmp_path: Path, started: list[TestClient]) -> None:
    engine = _sqlite(tmp_path / "db.sqlite")
    _stamp(engine, "0000")

    response = _client(engine, started).get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "ok", "migrations": "pending"}


def test_not_ready_when_the_database_is_unreachable(
    tmp_path: Path, started: list[TestClient]
) -> None:
    engine = _sqlite(tmp_path / "missing-dir" / "db.sqlite")

    response = _client(engine, started).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "service": "control-api",
        "status": "unavailable",
        "checks": {"database": "failed"},
    }
    assert "missing-dir" not in response.text  # no paths or connection details


def test_a_hung_database_probe_still_gets_a_prompt_answer() -> None:
    # Models a database host whose lookup or connect never returns promptly.
    def hang() -> Any:
        time.sleep(1.5)
        raise OSError("never connected")

    engine = create_engine("sqlite://", creator=hang)

    started = time.monotonic()
    checks = readiness_checks(engine, deadline_seconds=0.2)

    assert checks == {"database": "failed"}
    assert time.monotonic() - started < 1.0
