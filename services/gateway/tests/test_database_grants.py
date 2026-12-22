"""The gateway's database role has a grant for every table the gateway uses (ADR 0032).

The gateway connects as ``tenax_gateway``, whose grants are listed in the control
API's migrations (0010, and each later one that gives it a table). A table added to
the gateway's definitions without a grant would work in the unit tests (SQLite has no
privileges) and fail in production; this test fails first. Whether each grant is
*enough* (insert, update) is proved by the smoke test, which runs every write path
against PostgreSQL as this role.
"""

import ast
from pathlib import Path

import app.metering.tables
import app.routing.tables  # noqa: F401  (both register their tables)
from app.auth.tables import metadata

MIGRATIONS = Path(__file__).resolve().parents[2] / "control_api" / "migrations" / "versions"


def granted() -> list[str]:
    """Every table named in a ``GATEWAY_*`` tuple of any migration."""
    found: list[str] = []
    for migration in sorted(MIGRATIONS.glob("*.py")):
        tree = ast.parse(migration.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name.startswith("GATEWAY_") and isinstance(node.value, ast.Tuple):
                    found.extend(ast.literal_eval(node.value))
    return found


def test_every_table_the_gateway_defines_is_granted() -> None:
    # virtual_api_keys: read, and last_used_at written (a column grant).
    assert set(metadata.tables) == {*granted(), "virtual_api_keys"}


def test_no_table_is_granted_twice() -> None:
    tables = granted()

    assert len(tables) == len(set(tables))
