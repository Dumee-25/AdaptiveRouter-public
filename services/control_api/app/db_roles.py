"""Let the gateway sign in to the database as itself: ``python -m app.db_roles``.

Run by the migrate job after ``alembic upgrade head``. Migration 0010 creates the
``tenax_gateway`` role with exactly the grants the gateway needs, ``NOLOGIN``. This
gives it a password (``GATEWAY_DATABASE_PASSWORD``) so the gateway can connect as
it instead of as the schema owner (ADR 0032).

The password never travels in a statement: a SCRAM-SHA-256 verifier is computed
here and sent instead, the same thing PostgreSQL stores, so it cannot leak through
a statement log. Running it again with another password rotates it; connections
already open keep working until they close.
"""

import base64
import hashlib
import hmac
import logging
import secrets
import sys

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from app.settings import Settings

logger = logging.getLogger("tenax.db_roles")

GATEWAY_ROLE = "tenax_gateway"
SCRAM_ITERATIONS = 4096  # PostgreSQL's default
# A transaction left open is a lock held; the gateway never needs one this long.
IDLE_IN_TRANSACTION_TIMEOUT = "60s"


def scram_verifier(
    password: str, *, salt: bytes | None = None, iterations: int = SCRAM_ITERATIONS
) -> str:
    """The SCRAM-SHA-256 verifier PostgreSQL stores for ``password`` (RFC 7677).

    PostgreSQL accepts one in ``PASSWORD '...'`` and stores it as is.
    """
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def _libpq_url(database_url: str) -> str:
    """The SQLAlchemy URL as a libpq one (``postgresql+psycopg://`` -> ``postgresql://``)."""
    url = make_url(database_url)
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def provision(database_url: str, password: str) -> None:
    with psycopg.connect(_libpq_url(database_url), autocommit=True) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (GATEWAY_ROLE,)
        ).fetchone()
        if exists is None:
            raise SystemExit(
                f"The role {GATEWAY_ROLE} does not exist: run `alembic upgrade head` first."
            )
        role = sql.Identifier(GATEWAY_ROLE)
        connection.execute(
            sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                role, sql.Literal(scram_verifier(password))
            )
        )
        connection.execute(
            sql.SQL("ALTER ROLE {} SET idle_in_transaction_session_timeout = {}").format(
                role, sql.Literal(IDLE_IN_TRANSACTION_TIMEOUT)
            )
        )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    if make_url(settings.database_url).get_backend_name() != "postgresql":
        logger.info("not PostgreSQL: there are no database roles to provision")
        return 0
    if settings.gateway_database_password is None:
        logger.info(
            "GATEWAY_DATABASE_PASSWORD is not set: %s stays NOLOGIN, and the gateway "
            "must connect some other way",
            GATEWAY_ROLE,
        )
        return 0
    provision(settings.database_url, settings.gateway_database_password.get_secret_value())
    logger.info("%s may sign in, with its own grants only", GATEWAY_ROLE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
