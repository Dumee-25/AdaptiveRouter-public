"""The account operator's CLI: what an e-mail channel would do, done by an operator (ADR 0036)."""

import io
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import admin_cli
from app.models import AuditEvent, OrganizationMembership, User
from app.settings import Settings
from tests.conftest import PASSWORD, Actor, ActorFactory, FakeClock, create_org, error_of

NEW_PASSWORD = "an-operator-set-password-7"


def cli(
    engine: Engine,
    settings: Settings,
    *argv: str,
    stdin: str = "",
    monkeypatch: pytest.MonkeyPatch,
    now: datetime | None = None,
) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return admin_cli.run([*argv, "--actor", "cli:test"], settings=settings, engine=engine, now=now)


def events(engine: Engine) -> list[tuple[str, str, dict[str, object]]]:
    with Session(engine) as db:
        rows = db.execute(
            select(AuditEvent.event, AuditEvent.actor, AuditEvent.event_metadata).order_by(
                AuditEvent.occurred_at
            )
        ).all()
    return [(e, a, m) for e, a, m in rows]


def test_a_password_reset_ends_every_session_and_is_audited(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alice = people("alice@example.com")
    create_org(alice)

    status = cli(
        engine,
        settings,
        "reset-password",
        "Alice@Example.com",
        "--password-stdin",
        stdin=NEW_PASSWORD + "\n",
        monkeypatch=monkeypatch,
    )

    assert status == 0
    error_of(alice.get("/api/v1/me"), 401, "UNAUTHORIZED")
    error_of(Actor(app, "alice@example.com").login(), 401, "UNAUTHORIZED")
    assert Actor(app, "alice@example.com").login(NEW_PASSWORD).status_code == 200
    assert ("auth.password_reset", "cli:test", {"sessions_revoked": 1}) in events(engine)
    output = capsys.readouterr()
    assert NEW_PASSWORD not in output.out + output.err


def test_a_password_is_never_taken_from_the_command_line() -> None:
    with pytest.raises(SystemExit):
        admin_cli._parser().parse_args(["reset-password", "a@example.com", "--password", "x"])


def test_a_short_password_is_refused(
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    people("alice@example.com")

    status = cli(
        engine,
        settings,
        "reset-password",
        "alice@example.com",
        "--password-stdin",
        stdin="short\n",
        monkeypatch=monkeypatch,
    )

    assert status == 1
    assert "at least 12 characters" in capsys.readouterr().err


def test_disabling_signs_out_and_refuses_sign_in_until_enabled(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = people("alice@example.com")
    create_org(alice)

    assert cli(engine, settings, "disable", "alice@example.com", monkeypatch=monkeypatch) == 0
    error_of(alice.get("/api/v1/me"), 401, "UNAUTHORIZED")
    error_of(Actor(app, "alice@example.com").login(), 401, "UNAUTHORIZED")

    assert cli(engine, settings, "enable", "alice@example.com", monkeypatch=monkeypatch) == 0
    assert Actor(app, "alice@example.com").login().status_code == 200
    names = [e for e, _, _ in events(engine)]
    assert names.index("user.disabled") < names.index("user.enabled")


def test_unlock_lifts_a_lock(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    people("alice@example.com")
    attacker = Actor(app, "alice@example.com")
    for _ in range(10):
        attacker.login("wrong password here")
    error_of(attacker.login(), 429, "RATE_LIMITED")

    assert cli(engine, settings, "unlock", "alice@example.com", monkeypatch=monkeypatch) == 0

    assert Actor(app, "alice@example.com").login().status_code == 200


def test_revoking_sessions_signs_out_everywhere(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = people("alice@example.com")
    phone = Actor(app, "alice@example.com")
    phone.login()

    status = cli(engine, settings, "revoke-sessions", "alice@example.com", monkeypatch=monkeypatch)

    assert status == 0
    error_of(alice.get("/api/v1/me"), 401, "UNAUTHORIZED")
    error_of(phone.get("/api/v1/me"), 401, "UNAUTHORIZED")


def test_an_operator_can_onboard_someone_without_sign_up(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = people("owner@example.com")
    org_id = create_org(owner)["id"]

    assert (
        cli(
            engine,
            settings,
            "create-user",
            "dana@example.com",
            "--password-stdin",
            stdin=NEW_PASSWORD + "\n",
            monkeypatch=monkeypatch,
        )
        == 0
    )
    assert (
        cli(
            engine,
            settings,
            "add-member",
            "dana@example.com",
            "--org",
            org_id,
            "--role",
            "viewer",
            monkeypatch=monkeypatch,
        )
        == 0
    )

    dana = Actor(app, "dana@example.com", NEW_PASSWORD)
    assert dana.login().status_code == 200
    roles = [m["role"] for m in dana.get("/api/v1/me").json()["memberships"]]
    assert roles == ["viewer"]
    assert ("member.added", "cli:test", {"role": "viewer"}) in events(engine)
    with Session(engine) as db:
        user = db.scalar(select(User).where(User.email == "dana@example.com"))
        assert user is not None
        assert NEW_PASSWORD not in user.password_hash


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["disable", "nobody@example.com"], "no account with that e-mail"),
        (["disable", "not-an-address"], "not an e-mail address"),
        (
            ["add-member", "alice@example.com", "--org", "nope", "--role", "viewer"],
            "--org is not an organization id",
        ),
        (
            [
                "add-member",
                "alice@example.com",
                "--org",
                "00000000-0000-0000-0000-000000000001",
                "--role",
                "viewer",
            ],
            "no such organization",
        ),
    ],
)
def test_mistakes_are_explained_and_change_nothing(
    argv: list[str],
    message: str,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    people("alice@example.com")

    assert cli(engine, settings, *argv, monkeypatch=monkeypatch) == 1

    assert message in capsys.readouterr().err
    with Session(engine) as db:
        assert db.scalar(select(OrganizationMembership.id)) is None


def test_list_users_shows_state_and_live_sessions(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    people("alice@example.com")
    for _ in range(10):
        Actor(app, "bob@example.com").login("nothing")  # no such account: no row
    people("carol@example.com")
    with Session(engine) as db, db.begin():
        carol = db.scalar(select(User).where(User.email == "carol@example.com"))
        assert carol is not None
        carol.locked_until = clock() + timedelta(hours=1)

    assert cli(engine, settings, "list-users", monkeypatch=monkeypatch, now=clock()) == 0

    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == ["alice@example.com", "carol@example.com"]
    assert "active  sessions=1" in lines[0]
    assert "active locked" in lines[1]
    assert PASSWORD not in "\n".join(lines)
