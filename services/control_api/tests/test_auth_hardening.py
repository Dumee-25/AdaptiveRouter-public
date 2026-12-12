"""Phase 7 sign-in hardening (ADR 0036): limits per client address, password change.

The per-account lock is in ``test_auth_api.py``. These are the limits that hold
whatever the account: one address trying many accounts, or creating many.
"""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.identity import throttle
from app.main import create_app
from app.models import AuditEvent, AuthThrottle, UserSession
from tests.conftest import (
    PASSWORD,
    Actor,
    ActorFactory,
    FakeClock,
    create_org,
    error_of,
    make_settings,
)

LOGIN = "/api/v1/auth/login"
SIGNUP = "/api/v1/auth/signup"
CHANGE = "/api/v1/auth/password"
NEW_PASSWORD = "a-brand-new-password-42"


@pytest.fixture
def limited(engine: Engine, database_url: str, clock: FakeClock) -> Iterator[FastAPI]:
    """An API behind the console: it believes the relayed address, with small limits."""
    application = create_app(
        make_settings(
            database_url,
            trust_client_ip_header=True,
            login_ip_max_attempts=3,
            login_ip_window_seconds=300,
            signup_ip_max_attempts=2,
            signup_ip_window_seconds=3600,
        ),
        engine=engine,
        clock=clock,
    )
    with TestClient(application):
        yield application


def from_address(app: FastAPI, address: str) -> TestClient:
    return TestClient(
        app,
        raise_server_exceptions=False,
        base_url="http://api.test",
        headers={throttle.CLIENT_IP_HEADER: address},
    )


def login(client: TestClient, email: str, password: str = PASSWORD) -> Any:
    return client.post(LOGIN, json={"email": email, "password": password})


# --- sign-in, per address ---------------------------------------------------------------


def test_failures_from_one_address_are_limited_across_accounts(
    limited: FastAPI, clock: FakeClock
) -> None:
    owner = from_address(limited, "198.51.100.1")
    assert owner.post(SIGNUP, json={"email": "alice@example.com", "password": PASSWORD}).is_success
    attacker = from_address(limited, "203.0.113.7")

    for victim in ("bob@example.com", "carol@example.com", "alice@example.com"):
        error_of(login(attacker, victim, "guessed password"), 401, "UNAUTHORIZED")

    refused = login(attacker, "alice@example.com")  # even the right password
    error_of(refused, 429, "RATE_LIMITED")
    assert 0 < int(refused.headers["retry-after"]) <= 300
    # Another address is not affected, and the account itself is not locked.
    assert login(owner, "alice@example.com").status_code == 200

    clock.advance(seconds=301)
    assert login(attacker, "alice@example.com").status_code == 200


def test_successful_sign_ins_do_not_count(limited: FastAPI) -> None:
    office = from_address(limited, "198.51.100.20")
    for n in range(2):
        assert office.post(SIGNUP, json={"email": f"p{n}@example.com", "password": PASSWORD})

    for _ in range(5):  # a shared office address signing in all day
        for n in range(2):
            assert login(office, f"p{n}@example.com").status_code == 200


def test_an_ipv6_client_counts_per_64(limited: FastAPI) -> None:
    for n in range(3):
        login(from_address(limited, f"2001:db8:1:2::{n + 1}"), "x@example.com", "wrong")

    neighbour = from_address(limited, "2001:db8:1:2:ffff::9")  # same /64
    error_of(login(neighbour, "x@example.com", "wrong"), 429, "RATE_LIMITED")
    elsewhere = from_address(limited, "2001:db8:1:3::1")
    error_of(login(elsewhere, "x@example.com", "wrong"), 401, "UNAUTHORIZED")


def test_the_relayed_address_is_ignored_unless_trusted(
    engine: Engine, database_url: str, clock: FakeClock
) -> None:
    application = create_app(
        make_settings(database_url, login_ip_max_attempts=2), engine=engine, clock=clock
    )
    with TestClient(application):
        # Each request claims a new address; untrusted, they are all the one peer.
        for n in range(2):
            client = from_address(application, f"192.0.2.{n + 1}")
            error_of(login(client, "x@example.com", "wrong"), 401, "UNAUTHORIZED")
        error_of(
            login(from_address(application, "192.0.2.99"), "x@example.com", "wrong"),
            429,
            "RATE_LIMITED",
        )


def test_the_address_is_stored_only_as_a_hash(limited: FastAPI, engine: Engine) -> None:
    login(from_address(limited, "203.0.113.50"), "x@example.com", "wrong")

    with Session(engine) as db:
        rows = db.scalars(select(AuthThrottle)).all()
    assert [(r.scope, r.attempts) for r in rows] == [("login", 1)]
    assert "203.0.113" not in rows[0].key_hash
    assert len(rows[0].key_hash) == 64


# --- sign-up, per address -----------------------------------------------------------------


def test_sign_ups_from_one_address_are_limited(limited: FastAPI, clock: FakeClock) -> None:
    client = from_address(limited, "203.0.113.9")

    for n in range(2):
        body = {"email": f"new{n}@example.com", "password": PASSWORD}
        assert client.post(SIGNUP, json=body).status_code == 201

    refused = client.post(SIGNUP, json={"email": "new2@example.com", "password": PASSWORD})
    error_of(refused, 429, "RATE_LIMITED")
    assert (
        from_address(limited, "198.51.100.3")
        .post(SIGNUP, json={"email": "new3@example.com", "password": PASSWORD})
        .is_success
    )

    clock.advance(hours=1, seconds=1)
    body = {"email": "new2@example.com", "password": PASSWORD}
    assert client.post(SIGNUP, json=body).status_code == 201


# --- the address --------------------------------------------------------------------------


def request_from(peer: str | None, header: str | None = None) -> Request:
    headers = [] if header is None else [(throttle.CLIENT_IP_HEADER.encode(), header.encode())]
    scope: dict[str, Any] = {
        "type": "http",
        "headers": headers,
        "client": None if peer is None else (peer, 50000),
    }
    return Request(scope)


@pytest.mark.parametrize(
    ("peer", "header", "trusted", "expected"),
    [
        ("203.0.113.4", None, False, "203.0.113.4"),
        ("203.0.113.4", "198.51.100.1", False, "203.0.113.4"),
        ("10.0.0.5", "198.51.100.1", True, "198.51.100.1"),
        ("10.0.0.5", " 198.51.100.1 ", True, "198.51.100.1"),
        ("::ffff:198.51.100.1", None, False, "198.51.100.1"),
        ("2001:db8::1", None, False, "2001:db8::/64"),
        ("testclient", None, False, "unknown"),
        (None, None, False, "unknown"),
        ("10.0.0.5", "not-an-address", True, "unknown"),
    ],
)
def test_the_client_address(
    peer: str | None, header: str | None, trusted: bool, expected: str, database_url: str
) -> None:
    settings = make_settings(database_url, trust_client_ip_header=trusted)

    assert throttle.client_address(request_from(peer, header), settings) == expected


def test_expired_windows_are_purged(engine: Engine, clock: FakeClock) -> None:
    limit = throttle.Limit("login", 5, 300)
    with Session(engine) as db:
        throttle.hit(db, limit, "203.0.113.1", now=clock())
        throttle.hit(db, limit, "203.0.113.2", now=clock() + timedelta(seconds=200))

        purged = throttle.purge_expired(
            db, now=clock() + timedelta(seconds=301), longest_window_seconds=300
        )
        db.commit()
        left = db.scalars(select(AuthThrottle)).all()

    assert purged == 1
    assert len(left) == 1


# --- changing a password --------------------------------------------------------------------


def change(actor: Actor, current: str, new: str = NEW_PASSWORD) -> Any:
    return actor.post(CHANGE, {"current_password": current, "new_password": new})


def test_changing_the_password_ends_every_other_session(
    app: FastAPI, people: ActorFactory, engine: Engine
) -> None:
    alice = people("alice@example.com")
    create_org(alice)
    laptop = Actor(app, "alice@example.com")
    assert laptop.login().status_code == 200

    response = change(alice, PASSWORD)

    assert response.status_code == 200
    assert response.json() == {"other_sessions_revoked": 1}
    assert alice.get("/api/v1/me").status_code == 200  # this session stays
    error_of(laptop.get("/api/v1/me"), 401, "UNAUTHORIZED")
    error_of(Actor(app, "alice@example.com").login(), 401, "UNAUTHORIZED")  # old password
    assert Actor(app, "alice@example.com").login(NEW_PASSWORD).status_code == 200
    with Session(engine) as db:
        events = db.execute(select(AuditEvent.event, AuditEvent.event_metadata)).all()
    changed = [m for e, m in events if e == "auth.password_changed"]
    assert changed == [{"other_sessions_revoked": 1}]
    assert NEW_PASSWORD not in str(events)
    assert PASSWORD not in str(events)


def test_the_current_password_is_required(
    app: FastAPI, people: ActorFactory, engine: Engine
) -> None:
    alice = people("alice@example.com")

    error_of(change(alice, "not my password"), 403, "FORBIDDEN")

    with Session(engine) as db:
        assert db.scalar(select(UserSession.revoked_at)) is None
    assert Actor(app, "alice@example.com").login().status_code == 200


def test_guessing_the_current_password_locks_the_account(
    app: FastAPI, people: ActorFactory, engine: Engine
) -> None:
    alice = people("alice@example.com")

    for _ in range(10):
        response = change(alice, "a guess")
    error_of(response, 403, "FORBIDDEN")

    # Ten wrong guesses: every session ends and sign-in is locked for a while.
    error_of(alice.get("/api/v1/me"), 401, "UNAUTHORIZED")
    error_of(Actor(app, "alice@example.com").login(), 429, "RATE_LIMITED")


def test_a_short_new_password_is_refused_without_echoing_it(people: ActorFactory) -> None:
    alice = people("alice@example.com")

    response = change(alice, PASSWORD, new="short-1")

    error = error_of(response, 400, "INVALID_REQUEST")
    assert "new_password" in error["message"]
    assert "short-1" not in response.text


def test_changing_the_password_needs_the_csrf_token(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    alice.csrf = None

    error_of(change(alice, PASSWORD), 403, "FORBIDDEN")


def test_changing_the_password_needs_a_session(app: FastAPI) -> None:
    error_of(change(Actor(app, "x@example.com"), PASSWORD), 401, "UNAUTHORIZED")
