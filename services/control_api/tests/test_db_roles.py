"""The gateway's database role: its password is sent as a SCRAM verifier, never as text.

The grants themselves are checked by ``test_migrations.py`` (rendered for PostgreSQL)
and by the smoke test against real PostgreSQL, where the gateway runs as this role.
"""

import base64
import hashlib
import hmac

import pytest

from app import db_roles

# RFC 7677 section 3: user "user", password "pencil".
SALT = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
AUTH_MESSAGE = (
    b"n=user,r=rOprNGfwEbeRWgbNEkqO,"
    b"r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
    b"c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
)


def test_the_verifier_matches_the_rfc_test_vector() -> None:
    verifier = db_roles.scram_verifier("pencil", salt=SALT)

    method, iterations_salt, keys = verifier.split("$")
    iterations, salt = iterations_salt.split(":")
    stored_key, server_key = (base64.b64decode(k) for k in keys.split(":"))
    assert (method, iterations, base64.b64decode(salt)) == ("SCRAM-SHA-256", "4096", SALT)

    # The server signature from the RFC proves the server key is right...
    signature = hmac.new(server_key, AUTH_MESSAGE, hashlib.sha256).digest()
    assert base64.b64encode(signature).decode() == "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="
    # ...and the client proof from the RFC, checked as the server would, the stored key.
    proof = base64.b64decode("dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
    client_signature = hmac.new(stored_key, AUTH_MESSAGE, hashlib.sha256).digest()
    client_key = bytes(a ^ b for a, b in zip(proof, client_signature, strict=True))
    assert hashlib.sha256(client_key).digest() == stored_key


def test_every_verifier_has_its_own_salt() -> None:
    first, second = db_roles.scram_verifier("same"), db_roles.scram_verifier("same")

    assert first != second
    assert "same" not in first


def test_the_libpq_url_keeps_the_credentials_and_drops_the_driver() -> None:
    url = db_roles._libpq_url("postgresql+psycopg://tenax:p%40ss@postgres:5432/tenax")

    assert url == "postgresql://tenax:p%40ss@postgres:5432/tenax"


def test_without_a_password_nothing_is_done(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/x")
    monkeypatch.delenv("GATEWAY_DATABASE_PASSWORD", raising=False)
    monkeypatch.setattr(db_roles, "provision", _must_not_run)

    with caplog.at_level("INFO", logger="tenax.db_roles"):
        assert db_roles.main() == 0
    assert "stays NOLOGIN" in caplog.text


def test_sqlite_has_no_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///unused.sqlite")
    monkeypatch.setenv("GATEWAY_DATABASE_PASSWORD", "a-password-of-sixteen")
    monkeypatch.setattr(db_roles, "provision", _must_not_run)

    assert db_roles.main() == 0


def test_a_short_password_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/x")
    monkeypatch.setenv("GATEWAY_DATABASE_PASSWORD", "tiny-secret")

    with pytest.raises(ValueError, match="gateway_database_password") as caught:
        db_roles.main()
    assert "tiny-secret" not in str(caught.value)  # the value is never echoed


def _must_not_run(*_: object) -> None:
    raise AssertionError("provision() must not run")
