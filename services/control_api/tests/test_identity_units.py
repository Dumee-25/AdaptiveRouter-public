"""Passwords, sessions and the role matrix, below the HTTP layer."""

import re
from datetime import timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.identity.passwords import PasswordService
from app.identity.rbac import (
    ROLE_PERMISSIONS,
    Permission,
    Role,
    can,
    may_assign,
    may_remove,
)
from app.identity.sessions import (
    create_session,
    csrf_matches,
    csrf_token_for,
    hash_token,
    resolve_session,
    revoke_session,
)
from app.models import User, UserSession
from tests.conftest import FakeClock

# --- passwords ------------------------------------------------------------------------


@pytest.fixture
def passwords() -> PasswordService:
    return PasswordService(time_cost=1, memory_kib=8, parallelism=1)


def test_a_password_is_stored_as_an_argon2id_hash(passwords: PasswordService) -> None:
    stored = passwords.hash("correct horse battery staple")

    assert stored.startswith("$argon2id$")
    assert "correct horse" not in stored
    assert passwords.hash("correct horse battery staple") != stored  # salted


def test_only_the_right_password_verifies(passwords: PasswordService) -> None:
    stored = passwords.hash("correct horse battery staple")

    assert passwords.verify(stored, "correct horse battery staple") is True
    assert passwords.verify(stored, "correct horse battery stapl") is False
    assert passwords.verify(stored, "") is False


def test_no_account_never_verifies_but_still_does_the_work(passwords: PasswordService) -> None:
    assert passwords.verify(None, "anything at all") is False
    # Even the decoy's own password does not get through for a missing account.
    assert passwords.verify(None, "tenax-no-such-account-0e6f1b53") is False


def test_a_malformed_stored_hash_is_a_failure_not_an_error(passwords: PasswordService) -> None:
    assert passwords.verify("not-a-hash", "whatever") is False


def test_a_cost_change_is_noticed_so_hashes_can_be_upgraded(passwords: PasswordService) -> None:
    old = passwords.hash("correct horse battery staple")
    stronger = PasswordService(time_cost=2, memory_kib=16, parallelism=1)

    assert stronger.needs_rehash(old) is True
    assert passwords.needs_rehash(old) is False


# --- sessions -------------------------------------------------------------------------


def make_user(db: Session, email: str = "a@example.com") -> User:
    user = User(email=email, password_hash="x", status="active", failed_login_count=0)
    db.add(user)
    db.flush()
    return user


def test_only_a_hash_of_the_token_is_stored(engine: Engine, clock: FakeClock) -> None:
    with Session(engine) as db:
        user = make_user(db)
        token, row = create_session(db, user.id, now=clock(), ttl_seconds=3600)
        lifetime = row.expires_at - row.created_at
        db.commit()

        stored = db.scalars(select(UserSession.token_hash)).all()

    assert stored == [hash_token(token)]
    assert token not in stored
    assert re.fullmatch(r"[0-9a-f]{64}", stored[0])
    assert lifetime == timedelta(hours=1)


def test_a_session_resolves_until_it_expires(engine: Engine, clock: FakeClock) -> None:
    with Session(engine) as db:
        user = make_user(db)
        token, _ = create_session(db, user.id, now=clock(), ttl_seconds=60)
        db.commit()

        assert resolve_session(db, token, now=clock()) is not None
        assert resolve_session(db, token, now=clock() + timedelta(seconds=59)) is not None
        assert resolve_session(db, token, now=clock() + timedelta(seconds=60)) is None


def test_unknown_revoked_and_disabled_sessions_do_not_resolve(
    engine: Engine, clock: FakeClock
) -> None:
    with Session(engine) as db:
        user = make_user(db)
        token, _ = create_session(db, user.id, now=clock(), ttl_seconds=3600)
        db.commit()

        assert resolve_session(db, "not-a-token", now=clock()) is None

        assert revoke_session(db, token, now=clock()) is True
        assert revoke_session(db, token, now=clock()) is False  # already revoked
        assert resolve_session(db, token, now=clock()) is None

        other_token, _ = create_session(db, user.id, now=clock(), ttl_seconds=3600)
        user.status = "disabled"
        db.commit()
        assert resolve_session(db, other_token, now=clock()) is None


def test_the_csrf_token_is_derived_from_the_session_token() -> None:
    first, second = "session-token-one", "session-token-two"

    assert csrf_token_for(first) == csrf_token_for(first)
    assert csrf_token_for(first) != csrf_token_for(second)
    assert first not in csrf_token_for(first)
    assert csrf_matches(first, csrf_token_for(first)) is True
    assert csrf_matches(first, csrf_token_for(second)) is False
    assert csrf_matches(first, None) is False
    assert csrf_matches(first, "") is False


# --- roles ----------------------------------------------------------------------------


def test_owners_can_do_everything_and_admins_everything_but_the_organization() -> None:
    assert ROLE_PERMISSIONS[Role.OWNER] == frozenset(Permission)
    assert ROLE_PERMISSIONS[Role.ADMIN] == frozenset(Permission) - {Permission.ORG_MANAGE}


@pytest.mark.parametrize(
    "permission",
    [
        Permission.MEMBERS_MANAGE,
        Permission.PROJECTS_CREATE,
        Permission.PROVIDERS_MANAGE,
        Permission.DEPLOYMENTS_MANAGE,
        Permission.ALIASES_MANAGE,
        Permission.KEYS_REVOKE,
        Permission.POLICIES_PUBLISH,
        Permission.AUDIT_READ,
    ],
)
def test_engineers_cannot_loosen_security_policy(permission: Permission) -> None:
    assert not can(Role.ENGINEER, permission)


def test_engineers_can_create_scoped_keys_and_try_policies() -> None:
    assert can(Role.ENGINEER, Permission.KEYS_CREATE)
    assert can(Role.ENGINEER, Permission.POLICIES_VALIDATE)
    assert can(Role.ENGINEER, Permission.PROVIDERS_READ)


def test_analysts_and_viewers_read_only_and_never_see_providers_or_keys() -> None:
    for role in (Role.ANALYST, Role.VIEWER):
        assert not can(role, Permission.PROVIDERS_READ)
        assert not can(role, Permission.KEYS_READ)
        assert not can(role, Permission.MEMBERS_READ)
        assert not any(
            p.value.endswith((".manage", ".create", ".revoke", ".publish"))
            for p in ROLE_PERMISSIONS[role]
        )


def test_insights_split_dashboards_from_spend_and_traces() -> None:
    # Viewers see traffic, latency and errors; spend and traces are for analysts up.
    assert can(Role.VIEWER, Permission.INSIGHTS_READ)
    assert not can(Role.VIEWER, Permission.SPEND_READ)
    assert not can(Role.VIEWER, Permission.TRACES_READ)
    for role in (Role.OWNER, Role.ADMIN, Role.ENGINEER, Role.ANALYST):
        assert can(role, Permission.INSIGHTS_READ)
        assert can(role, Permission.SPEND_READ)
        assert can(role, Permission.TRACES_READ)


@pytest.mark.parametrize(
    ("actor", "current", "new", "allowed"),
    [
        (Role.OWNER, None, Role.OWNER, True),
        (Role.OWNER, Role.ADMIN, Role.VIEWER, True),
        (Role.ADMIN, None, Role.ENGINEER, True),
        (Role.ADMIN, Role.VIEWER, Role.ANALYST, True),
        (Role.ADMIN, None, Role.ADMIN, False),  # cannot mint a peer
        (Role.ADMIN, None, Role.OWNER, False),
        (Role.ADMIN, Role.OWNER, Role.VIEWER, False),  # cannot demote an owner
        (Role.ADMIN, Role.ADMIN, Role.VIEWER, False),  # nor a peer
        (Role.ENGINEER, None, Role.VIEWER, False),
        (Role.VIEWER, None, Role.VIEWER, False),
    ],
)
def test_who_may_assign_which_role(
    actor: Role, current: Role | None, new: Role, allowed: bool
) -> None:
    assert may_assign(actor, current=current, new=new) is allowed


@pytest.mark.parametrize(
    ("actor", "target", "allowed"),
    [
        (Role.OWNER, Role.OWNER, True),
        (Role.ADMIN, Role.ENGINEER, True),
        (Role.ADMIN, Role.ADMIN, False),
        (Role.ADMIN, Role.OWNER, False),
        (Role.ENGINEER, Role.VIEWER, False),
    ],
)
def test_who_may_remove_whom(actor: Role, target: Role, allowed: bool) -> None:
    assert may_remove(actor, target=target) is allowed
