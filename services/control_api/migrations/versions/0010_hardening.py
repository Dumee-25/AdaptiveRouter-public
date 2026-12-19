"""Hardening: the gateway's own database role, and per-address sign-in throttling

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-12

Phase 7 (SPEC.md sections 13.1 and 13.5; ADRs 0032 and 0036).

- ``tenax_gateway``: a role with exactly what the gateway reads and writes, so a
  compromised gateway cannot read users, sessions, audit events or Lab data, and
  cannot change a policy, a key's hash or a catalog. It is created ``NOLOGIN``; the
  migrate job gives it a password (``python -m app.db_roles``) when
  ``GATEWAY_DATABASE_PASSWORD`` is set. A database whose migration user cannot
  create roles can have the role created beforehand: it is only created if missing.
  Roles belong to the cluster, not the database, so a downgrade revokes the grants
  and leaves the role.

  The grants are listed below as plain tuples. The gateway's tests read them and
  check them against its table definitions, so a table the gateway starts to use
  without a grant fails a test, not production. A later migration that gives the
  gateway a new table must grant it too.
- ``auth_throttles``: how many sign-in and sign-up attempts came from one client
  address in the current window. The address is stored only as a hash, and rows
  are deleted once their window has passed (``python -m app.retention``). Not
  tenant data: an attempt is made before anyone is known.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GATEWAY_ROLE = "tenax_gateway"
# Read only: keys and tenancy, the catalog, policies and their evidence, budgets.
GATEWAY_READS = (
    "organizations",
    "projects",
    "routing_policies",
    "routing_policy_versions",
    "evaluation_sets",
    "quality_gate_results",
    "provider_accounts",
    "deployments",
    "capability_profiles",
    "rate_cards",
    "model_aliases",
    "alias_deployments",
    "budget_accounts",
)
# Written once and never changed: the ledger's facts and the decisions.
GATEWAY_APPENDS = (
    "routing_decisions",
    "shadow_decisions",
    "upstream_attempts",
    "usage_observations",
    "cost_observations",
)
# Written and then updated: a request's outcome, budget periods and holds, the
# output-length statistics.
GATEWAY_UPDATES = (
    "inference_requests",
    "budget_periods",
    "budget_reservations",
    "output_token_stats",
)
# virtual_api_keys: read, and only its last_used_at column written.


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "auth_throttles",
        # "login" or "signup".
        sa.Column("scope", sa.String(length=16), nullable=False),
        # SHA-256 of the client address: never the address itself.
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("scope", "key_hash", name=op.f("pk_auth_throttles")),
    )
    op.create_index("ix_auth_throttles_window_start", "auth_throttles", ["window_start"])

    if not _is_postgresql():
        return
    # Every name below is a constant of this module, never input.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{GATEWAY_ROLE}') THEN
                CREATE ROLE {GATEWAY_ROLE} NOLOGIN;
            END IF;
        END
        $$
        """  # noqa: S608
    )
    op.execute(f"GRANT USAGE ON SCHEMA public TO {GATEWAY_ROLE}")
    op.execute(f"GRANT SELECT ON {', '.join(GATEWAY_READS)} TO {GATEWAY_ROLE}")
    op.execute(f"GRANT SELECT, INSERT ON {', '.join(GATEWAY_APPENDS)} TO {GATEWAY_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {', '.join(GATEWAY_UPDATES)} TO {GATEWAY_ROLE}")
    op.execute(f"GRANT SELECT, UPDATE (last_used_at) ON virtual_api_keys TO {GATEWAY_ROLE}")


def downgrade() -> None:
    if _is_postgresql():
        tables = (*GATEWAY_READS, *GATEWAY_APPENDS, *GATEWAY_UPDATES, "virtual_api_keys")
        op.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{GATEWAY_ROLE}') THEN
                    REVOKE ALL ON {", ".join(tables)} FROM {GATEWAY_ROLE};
                    REVOKE USAGE ON SCHEMA public FROM {GATEWAY_ROLE};
                END IF;
            END
            $$
            """  # noqa: S608
        )
    op.drop_index("ix_auth_throttles_window_start", table_name="auth_throttles")
    op.drop_table("auth_throttles")
