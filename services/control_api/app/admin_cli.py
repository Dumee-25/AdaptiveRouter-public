"""Operate people's accounts from a terminal, with direct access to the database.

Tenax has no e-mail channel, so there is no self-service password reset, no
invitation link and no address verification (ADR 0036). An operator who can reach
the database does those things here instead, after checking who is asking by some
other means:

    python -m app.admin_cli create-user EMAIL [--display-name NAME]
    python -m app.admin_cli add-member EMAIL --org ORG_ID --role ROLE
    python -m app.admin_cli reset-password EMAIL
    python -m app.admin_cli disable EMAIL
    python -m app.admin_cli enable EMAIL
    python -m app.admin_cli unlock EMAIL
    python -m app.admin_cli revoke-sessions EMAIL
    python -m app.admin_cli list-users

A new password is read from standard input (``--password-stdin``) or asked for
without echo, never taken from the command line, where it would land in the shell
history and the process list. Resetting a password, disabling an account and
revoking sessions all end the person's sessions. Every change is recorded in the
audit log of each organization the person belongs to, under ``--actor``.
"""

import argparse
import getpass
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app import audit
from app.api.v1.common import normalize_email
from app.db import create_db_engine
from app.errors import ApiError
from app.identity.passwords import PasswordService
from app.identity.rbac import Role
from app.identity.sessions import revoke_other_sessions
from app.models import Organization, OrganizationMembership, User, UserSession
from app.settings import Settings


class CliError(Exception):
    """Something the operator can fix; printed as ``error: ...`` with exit status 1."""


def _default_actor() -> str:
    try:
        return f"cli:{getpass.getuser()}"
    except (KeyError, OSError):  # an arbitrary container uid has no passwd entry
        return "cli"


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--actor", default=None, help="name recorded in the audit log")
    parser = argparse.ArgumentParser(
        prog="python -m app.admin_cli",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("list-users", parents=[common], help="accounts and their state")

    create = commands.add_parser("create-user", parents=[common], help="add an account")
    create.add_argument("email")
    create.add_argument("--display-name", default=None)
    create.add_argument("--password-stdin", action="store_true")

    member = commands.add_parser(
        "add-member", parents=[common], help="give an account a role in an organization"
    )
    member.add_argument("email")
    member.add_argument("--org", required=True, help="organization id")
    member.add_argument("--role", required=True, choices=[r.value for r in Role])

    reset = commands.add_parser(
        "reset-password", parents=[common], help="set a new password; ends every session"
    )
    reset.add_argument("email")
    reset.add_argument("--password-stdin", action="store_true")

    for name, text in [
        ("disable", "refuse sign-in and end every session"),
        ("enable", "allow sign-in again"),
        ("unlock", "lift a lock after failed sign-ins"),
        ("revoke-sessions", "end every session (sign out everywhere)"),
    ]:
        commands.add_parser(name, parents=[common], help=text).add_argument("email")
    return parser


def _read_password(from_stdin: bool, minimum: int) -> str:
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("new password: ")
        if getpass.getpass("again: ") != password:
            raise CliError("the two passwords differ")
    if len(password) < minimum:
        raise CliError(f"the password must be at least {minimum} characters")
    return password


def _user(session: Session, email: str) -> User:
    try:
        normalized = normalize_email(email)
    except ApiError as exc:
        raise CliError("not an e-mail address") from exc
    user = session.scalar(select(User).where(User.email == normalized))
    if user is None:
        raise CliError("no account with that e-mail")
    return user


def _audit(session: Session, user: User, *, actor: str, event: str, **metadata: object) -> None:
    for org_id in session.scalars(
        select(OrganizationMembership.org_id).where(OrganizationMembership.user_id == user.id)
    ):
        audit.record(
            session,
            org_id=org_id,
            actor=actor,
            event=event,
            subject=f"user:{user.id}",
            metadata=dict(metadata),
        )


def _passwords(settings: Settings) -> PasswordService:
    return PasswordService(
        time_cost=settings.argon2_time_cost,
        memory_kib=settings.argon2_memory_kib,
        parallelism=settings.argon2_parallelism,
    )


def _dispatch(
    args: argparse.Namespace, session: Session, settings: Settings, actor: str, now: datetime
) -> int:
    command: str = args.command
    if command == "list-users":
        sessions = (
            select(UserSession.user_id, func.count().label("live"))
            .where(UserSession.revoked_at.is_(None), UserSession.expires_at > now)
            .group_by(UserSession.user_id)
            .subquery()
        )
        rows = session.execute(
            select(User, sessions.c.live)
            .outerjoin(sessions, sessions.c.user_id == User.id)
            .order_by(User.email)
        ).all()
        if not rows:
            print("no accounts")
        for user, live in rows:
            locked = (
                " locked"
                if user.locked_until is not None and _aware(user.locked_until) > now
                else ""
            )
            print(f"{user.email}  {user.status}{locked}  sessions={live or 0}  id={user.id}")
        return 0

    if command == "create-user":
        try:
            email = normalize_email(args.email)
        except ApiError as exc:
            raise CliError("not an e-mail address") from exc
        if session.scalar(select(User.id).where(User.email == email)) is not None:
            raise CliError("an account with that e-mail already exists")
        password = _read_password(args.password_stdin, settings.password_min_length)
        user = User(
            email=email,
            password_hash=_passwords(settings).hash(password),
            display_name=args.display_name,
            status="active",
            failed_login_count=0,
        )
        session.add(user)
        session.flush()
        print(f"created {email} (id={user.id}); give it a role with add-member")
        return 0

    if command == "add-member":
        user = _user(session, args.email)
        try:
            org_id = UUID(args.org)
        except ValueError as exc:
            raise CliError("--org is not an organization id") from exc
        if session.get(Organization, org_id) is None:
            raise CliError("no such organization")
        existing = session.scalar(
            select(OrganizationMembership).where(
                OrganizationMembership.org_id == org_id,
                OrganizationMembership.user_id == user.id,
            )
        )
        if existing is not None:
            raise CliError(f"already a member, as {existing.role}")
        session.add(OrganizationMembership(org_id=org_id, user_id=user.id, role=args.role))
        audit.record(
            session,
            org_id=org_id,
            actor=actor,
            event="member.added",
            subject=f"user:{user.id}",
            metadata={"role": args.role},
        )
        print(f"{user.email} is now {args.role} of {org_id}")
        return 0

    user = _user(session, args.email)
    if command == "reset-password":
        password = _read_password(args.password_stdin, settings.password_min_length)
        user.password_hash = _passwords(settings).hash(password)
        user.failed_login_count = 0
        user.locked_until = None
        revoked = revoke_other_sessions(session, user.id, keep=None, now=now)
        _audit(session, user, actor=actor, event="auth.password_reset", sessions_revoked=revoked)
        print(f"password reset for {user.email}; {revoked} session(s) ended")
    elif command == "disable":
        user.status = "disabled"
        revoked = revoke_other_sessions(session, user.id, keep=None, now=now)
        _audit(session, user, actor=actor, event="user.disabled", sessions_revoked=revoked)
        print(f"{user.email} disabled; {revoked} session(s) ended")
    elif command == "enable":
        user.status = "active"
        _audit(session, user, actor=actor, event="user.enabled")
        print(f"{user.email} enabled")
    elif command == "unlock":
        user.failed_login_count = 0
        user.locked_until = None
        _audit(session, user, actor=actor, event="auth.unlocked")
        print(f"{user.email} unlocked")
    elif command == "revoke-sessions":
        revoked = revoke_other_sessions(session, user.id, keep=None, now=now)
        _audit(session, user, actor=actor, event="auth.sessions_revoked", sessions_revoked=revoked)
        print(f"{revoked} session(s) of {user.email} ended")
    else:  # pragma: no cover - argparse refuses anything else
        raise CliError(f"unknown command {command}")
    return 0


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def run(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    now: datetime | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = settings or Settings()
    except ValidationError as exc:
        names = ", ".join(str(error["loc"][0]).upper() for error in exc.errors() if error["loc"])
        print(f"error: invalid configuration: {names}", file=sys.stderr)
        return 1

    owned = engine is None
    db_engine = engine or create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    actor = args.actor or _default_actor()
    try:
        with Session(db_engine) as session, session.begin():
            return _dispatch(args, session, settings, actor, now or datetime.now(UTC))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if owned:
            db_engine.dispose()


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
