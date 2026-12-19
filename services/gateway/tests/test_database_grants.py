"""The gateway's database role has a grant for every table the gateway uses (ADR 0032).

The gateway connects as ``tenax_gateway``, whose grants are listed in the control
API's migration 0010. A table added to the gateway's definitions without a grant
would work in the unit tests (SQLite has no privileges) and fail in production;
this test fails first. Whether each grant is *enough* (insert, update) is proved by
the smoke test, which runs every write path against PostgreSQL as this role.
"""

import ast
from pathlib import Path

import app.metering.tables
import app.routing.tables  # noqa: F401  (both register their tables)
from app.auth.tables import metadata

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "control_api"
    / "migrations"
    / "versions"
    / "0010_hardening.py"
)


def granted() -> dict[str, set[str]]:
    tree = ast.parse(MIGRATION.read_text(encoding="utf-8"))
    found: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name.startswith("GATEWAY_") and isinstance(node.value, ast.Tuple):
                found[name] = set(ast.literal_eval(node.value))
    return found


def test_every_table_the_gateway_defines_is_granted() -> None:
    grants = granted()
    covered = (
        grants["GATEWAY_READS"]
        | grants["GATEWAY_APPENDS"]
        | grants["GATEWAY_UPDATES"]
        | {"virtual_api_keys"}  # read, and last_used_at written (a column grant)
    )

    assert set(metadata.tables) == covered


def test_no_table_is_granted_twice() -> None:
    grants = granted()
    lists = [grants["GATEWAY_READS"], grants["GATEWAY_APPENDS"], grants["GATEWAY_UPDATES"]]

    assert sum(len(names) for names in lists) == len(set().union(*lists))
