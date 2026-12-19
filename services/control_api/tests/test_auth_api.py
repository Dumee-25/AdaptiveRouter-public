"""Sign-up, sign-in, sessions and CSRF over HTTP."""

from fastapi import FastAPI
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import AuditEvent, User, UserSession
from tests.conftest import (
    PASSWORD,
    Actor,
    ActorFactory,
    FakeClock,
    create_org,
    error_of,
    make_settings,
    production_settings,
)

SIGNUP = "/api/v1/auth/signup"
LOGIN = "/api/v1/auth/login"


# --- sign-up --------------------------------------------------------------------------


def test_signing_up_creates_an_account_and_returns_no_secret(app: FastAPI) -> None:
    actor = Actor(app, "Alice@Example.com")

    response = actor.signup()

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "alice@example.com"  # stored lower-cased
    assert set(body) == {"id", "email", "display_name"}
    assert PASSWORD not in response.text


def test_the_password_is_stored_hashed(app: FastAPI, engine: Engine) -> None:
    Actor(app, "alice@example.com").signup()

    with Session(engine) as db:
        stored = db.scalar(select(User.password_hash))

    assert stored is not None
    assert stored.startswith("$argon2id$")
    assert PASSWORD not in stored


def test_an_e_mail_is_registered_once_regardless_of_case(app: FastAPI) -> None:
    assert Actor(app, "alice@example.com").signup().status_code == 201

    again = Actor(app, "ALICE@example.com").signup()

    error_of(again, 409, "CONFLICT")


def test_a_weak_password_or_bad_e_mail_is_refused_without_echoing_them(app: FastAPI) -> None:
    short = Actor(app, "a@example.com", password="short-pw").signup()
    error = error_of(short, 400, "INVALID_REQUEST")
    assert "at least 12" in error["message"]
    assert "short-pw" not in short.text

    bad = Actor(app, "not-an-email").signup()
    error_of(bad, 400, "INVALID_REQUEST")
    assert "not-an-email" not in bad.text


def test_unknown_fields_are_rejected(app: FastAPI) -> None:
    actor = Actor(app, "a@example.com")

    response = actor.client.post(
        SIGNUP, json={"email": "a@example.com", "password": PASSWORD, "role": "owner"}
    )

    error_of(response, 400, "INVALID_REQUEST")


def test_signup_can_be_switched_off(engine: Engine, database_url: str, clock: FakeClock) -> None:
    from fastapi.testclient import TestClient

    closed = create_app(
        make_settings(database_url, signup_enabled=False), engine=engine, clock=clock
    )
    with TestClient(closed):
        response = Actor(closed, "a@example.com").signup()

    error_of(response, 403, "FORBIDDEN")


def test_signup_is_off_by_default_outside_development(
    engine: Engine, database_url: str, clock: FakeClock
) -> None:
    from fastapi.testclient import TestClient

    hosted = create_app(
        production_settings(database_url),
        engine=engine,
        clock=clock,
    )
    with TestClient(hosted):
        response = Actor(hosted, "a@example.com").signup()

    error_of(response, 403, "FORBIDDEN")


# --- sign-in --------------------------------------------------------------------------


def test_signing_in_sets_an_httponly_session_cookie(app: FastAPI, people: ActorFactory) -> None:
    alice = people("alice@example.com")

    response = alice.login()

    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("tenax_session=")
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Path=/" in cookie
    assert "Secure" not in cookie  # development over plain HTTP
    body = response.json()
    assert body["csrf_token"]
    assert body["user"]["email"] == "alice@example.com"
    token = cookie.split(";")[0].split("=", 1)[1]
    assert token not in response.text  # the cookie value is not in the body


def test_the_cookie_is_secure_outside_development(
    engine: Engine, database_url: str, clock: FakeClock
) -> None:
    from fastapi.testclient import TestClient

    hosted = create_app(
        production_settings(database_url, signup_enabled=True),
        engine=engine,
        clock=clock,
    )
    with TestClient(hosted):
        actor = Actor(hosted, "a@example.com")
        assert actor.signup().status_code == 201
        response = actor.login()

    assert "Secure" in response.headers["set-cookie"]


def test_a_wrong_password_and_an_unknown_account_look_the_same(
    app: FastAPI, people: ActorFactory
) -> None:
    people("alice@example.com")

    wrong = Actor(app, "alice@example.com").login("not the password at all")
    unknown = Actor(app, "nobody@example.com").login()

    for response in (wrong, unknown):
        error = error_of(response, 401, "UNAUTHORIZED")
        assert error["message"] == "Invalid e-mail or password."
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]
    assert "set-cookie" not in wrong.headers


def test_a_malformed_e_mail_at_sign_in_is_just_a_failed_sign_in(app: FastAPI) -> None:
    response = Actor(app, "not-an-email").login()

    error_of(response, 401, "UNAUTHORIZED")


def test_repeated_failures_lock_the_account_for_a_while(
    app: FastAPI, people: ActorFactory, clock: FakeClock
) -> None:
    people("alice@example.com")
    attacker = Actor(app, "alice@example.com")

    for _ in range(10):
        error_of(attacker.login("wrong password here"), 401, "UNAUTHORIZED")

    locked = attacker.login("wrong password here")
    error_of(locked, 429, "RATE_LIMITED")
    assert int(locked.headers["retry-after"]) > 0
    # even the right password is refused while locked
    error_of(attacker.login(), 429, "RATE_LIMITED")

    clock.advance(seconds=901)
    assert attacker.login().status_code == 200


def test_a_successful_sign_in_resets_the_failure_count(
    app: FastAPI, people: ActorFactory, engine: Engine
) -> None:
    people("alice@example.com")
    actor = Actor(app, "alice@example.com")
    for _ in range(5):
        actor.login("wrong password here")

    assert actor.login().status_code == 200

    with Session(engine) as db:
        assert db.scalar(select(User.failed_login_count)) == 0


def test_a_disabled_account_cannot_sign_in(
    app: FastAPI, people: ActorFactory, engine: Engine
) -> None:
    people("alice@example.com")
    with Session(engine) as db:
        db.execute(update(User).values(status="disabled"))
        db.commit()

    error_of(Actor(app, "alice@example.com").login(), 401, "UNAUTHORIZED")


# --- the session ----------------------------------------------------------------------


def test_me_needs_a_session(app: FastAPI, people: ActorFactory) -> None:
    response = people.anonymous().get("/api/v1/me")

    error_of(response, 401, "UNAUTHORIZED")


def test_me_lists_the_users_organizations_and_roles(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    org = create_org(alice, "Acme")

    me = alice.get("/api/v1/me").json()

    assert me["user"]["email"] == "alice@example.com"
    (membership,) = me["memberships"]
    assert (membership["organization_id"], membership["organization_name"]) == (org["id"], "Acme")
    assert membership["role"] == "owner"
    assert "keys.create" in membership["permissions"]
    assert me["csrf_token"] == alice.csrf


def test_signing_out_revokes_the_session_even_for_a_copied_cookie(
    app: FastAPI, people: ActorFactory
) -> None:
    alice = people("alice@example.com")
    copied = alice.client.cookies.get("tenax_session")
    assert copied

    assert alice.post("/api/v1/auth/logout").status_code == 204

    assert alice.get("/api/v1/me").status_code == 401
    replay = Actor(app, "x@example.com")
    replay.client.cookies.set("tenax_session", copied)
    error_of(replay.get("/api/v1/me"), 401, "UNAUTHORIZED")


def test_a_session_expires(people: ActorFactory, clock: FakeClock) -> None:
    alice = people("alice@example.com")
    assert alice.get("/api/v1/me").status_code == 200

    for _ in range(11):  # in use all along, so never idle
        clock.advance(hours=1)
        assert alice.get("/api/v1/me").status_code == 200
    clock.advance(hours=2)

    error_of(alice.get("/api/v1/me"), 401, "UNAUTHORIZED")  # 13 hours: past its 12


def test_a_session_left_idle_ends(people: ActorFactory, clock: FakeClock) -> None:
    alice = people("alice@example.com")
    assert alice.get("/api/v1/me").status_code == 200

    clock.advance(minutes=119)
    assert alice.get("/api/v1/me").status_code == 200  # used again: the idle clock restarts
    clock.advance(minutes=119)
    assert alice.get("/api/v1/me").status_code == 200
    clock.advance(hours=2, minutes=1)

    error_of(alice.get("/api/v1/me"), 401, "UNAUTHORIZED")


def test_a_forged_cookie_is_not_a_session(app: FastAPI) -> None:
    forger = Actor(app, "x@example.com")
    forger.client.cookies.set("tenax_session", "a" * 43)

    error_of(forger.get("/api/v1/me"), 401, "UNAUTHORIZED")


def test_the_raw_token_is_never_in_the_database(
    app: FastAPI, people: ActorFactory, engine: Engine
) -> None:
    alice = people("alice@example.com")
    token = alice.client.cookies.get("tenax_session")

    with Session(engine) as db:
        hashes = db.scalars(select(UserSession.token_hash)).all()

    assert token is not None
    assert token not in hashes
    assert len(hashes) == 1


# --- CSRF and origin ------------------------------------------------------------------


def test_a_change_without_the_csrf_token_is_refused(people: ActorFactory) -> None:
    alice = people("alice@example.com")

    response = alice.client.post("/api/v1/organizations", json={"name": "Acme"})

    error_of(response, 403, "FORBIDDEN")
    assert "CSRF" in response.json()["error"]["message"]


def test_a_wrong_csrf_token_is_refused(people: ActorFactory) -> None:
    alice = people("alice@example.com")
    bob = people("bob@example.com")

    response = alice.client.post(
        "/api/v1/organizations", json={"name": "Acme"}, headers={"x-csrf-token": bob.csrf or ""}
    )

    error_of(response, 403, "FORBIDDEN")  # another session's token does not work


def test_reads_do_not_need_the_csrf_token(people: ActorFactory) -> None:
    alice = people("alice@example.com")

    assert alice.client.get("/api/v1/organizations").status_code == 200


def test_a_foreign_origin_is_refused_even_with_a_valid_token(people: ActorFactory) -> None:
    alice = people("alice@example.com")

    refused = alice.post(
        "/api/v1/organizations", {"name": "Acme"}, headers={"origin": "https://evil.example"}
    )
    allowed = alice.post(
        "/api/v1/organizations", {"name": "Acme"}, headers={"origin": "http://web.test"}
    )

    error_of(refused, 403, "FORBIDDEN")
    assert allowed.status_code == 201


# --- audit ----------------------------------------------------------------------------


def test_a_lockout_is_an_audit_event(app: FastAPI, people: ActorFactory, engine: Engine) -> None:
    alice = people("alice@example.com")
    create_org(alice)  # lockout events are recorded against the user's organizations
    attacker = Actor(app, "alice@example.com")

    for _ in range(10):
        attacker.login("wrong password here")

    with Session(engine) as db:
        events = db.scalars(select(AuditEvent.event)).all()
    assert "auth.locked" in events
