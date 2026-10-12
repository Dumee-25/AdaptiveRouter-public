"""Is the database reachable, and has it been migrated to this code's head?

The application never creates or alters tables itself, so a database that is
behind the code is not ready to serve.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as ProbeTimeout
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

# Hard deadline for a readiness answer. The driver's connect timeout does not
# cover DNS resolution, so a stopped database host can otherwise hold the probe
# for several seconds. The web console waits longer than this
# (apps/web/src/lib/service-status.ts) so a slow "not ready" is still reported
# as "not ready" rather than "unreachable".
READINESS_DEADLINE_SECONDS = 2.5

# A hung probe keeps its worker until the lookup returns; a small fixed pool
# bounds how many can pile up.
_probe_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="readiness-probe")


def alembic_config() -> Config:
    return Config(str(ALEMBIC_INI))


def expected_head() -> str:
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    if head is None:
        raise RuntimeError("No Alembic revisions found; the baseline migration is missing.")
    return head


def _probe(engine: Engine) -> dict[str, CheckState]:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            current = MigrationContext.configure(connection).get_current_revision()
    except SQLAlchemyError as exc:
        logger.warning("database check failed (%s)", type(exc).__name__)
        return {"database": "failed"}

    migrations: CheckState = "ok" if current == expected_head() else "pending"
    return {"database": "ok", "migrations": migrations}


def readiness_checks(
    engine: Engine, *, deadline_seconds: float = READINESS_DEADLINE_SECONDS
) -> dict[str, CheckState]:
    """Return the ``database`` and ``migrations`` checks within ``deadline_seconds``.

    Never raises and never leaks connection details. A probe that misses the
    deadline is reported as a failed database check.
    """
    future = _probe_pool.submit(_probe, engine)
    try:
        return future.result(timeout=deadline_seconds)
    except ProbeTimeout:
        logger.warning("database check exceeded %.1fs", deadline_seconds)
        return {"database": "failed"}
