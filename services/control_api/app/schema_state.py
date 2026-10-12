"""Is the database reachable, and has it been migrated to this code's head?

The application never creates or alters tables itself, so a database that is
behind the code is not ready to serve.
"""

import logging
from pathlib import Path
from typing import Literal

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger("tenax.control_api.schema_state")

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"

CheckState = Literal["ok", "failed", "pending"]


def alembic_config() -> Config:
    return Config(str(ALEMBIC_INI))


def expected_head() -> str:
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    if head is None:
        raise RuntimeError("No Alembic revisions found; the baseline migration is missing.")
    return head


def readiness_checks(engine: Engine) -> dict[str, CheckState]:
    """Return the ``database`` and ``migrations`` checks. Never raises, never leaks details."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            current = MigrationContext.configure(connection).get_current_revision()
    except SQLAlchemyError as exc:
        logger.warning("database check failed (%s)", type(exc).__name__)
        return {"database": "failed"}

    migrations: CheckState = "ok" if current == expected_head() else "pending"
    return {"database": "ok", "migrations": migrations}
