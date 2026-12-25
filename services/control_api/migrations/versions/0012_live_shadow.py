"""Live shadow: approved extra calls that try a shadow policy's choice

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-22

Phase 8 (SPEC.md sections 7.10 and 19; ADR 0048). Observe mode records what a shadow
policy would have chosen and calls nothing. Live shadow also makes that call, for a
sample of requests, after the served answer has gone out. It costs money and sends
the request to another model, so it runs only under an approval:

- ``live_shadow_configs``: at most one approval per project, for one shadow policy
  version, with a sample percentage, a daily spend limit and an end.
- ``live_shadow_days``: what those calls have cost each UTC day. The gateway adds a
  call's upper bound before it is made, in one conditional statement.
- ``live_shadow_results``: one row per sampled request whose routes differ: how both
  routes fared, or why no call was made. Never a prompt or an answer.
- ``inference_requests.origin`` gains ``shadow``: these calls are spend, so they are in
  the ledger like any other.

A downgrade fails while the ledger still holds ``shadow`` rows: relabelling spend
would falsify it. Delete them first (they are request metadata).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GATEWAY_ROLE = "tenax_gateway"
GATEWAY_READS = ("live_shadow_configs",)
GATEWAY_APPENDS = ("live_shadow_results",)
GATEWAY_UPDATES = ("live_shadow_days",)

Money = sa.Numeric(18, 8)
ORIGIN = "ck_inference_requests_origin_valid"


def _project_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["org_id", "project_id"],
        ["projects.org_id", "projects.id"],
        name=f"fk_{table}_org_id_project_id_projects",
    )


def _origins(allowed: str) -> None:
    with op.batch_alter_table("inference_requests") as batch:
        batch.drop_constraint(op.f(ORIGIN), type_="check")
        batch.create_check_constraint(op.f(ORIGIN), f"origin IN ({allowed})")


def upgrade() -> None:
    op.create_table(
        "live_shadow_configs",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("policy_version_id", sa.Uuid(), nullable=False),
        sa.Column("sample_percent", sa.Integer(), nullable=False),
        sa.Column("daily_limit_usd", Money, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_by", sa.String(length=200), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "sample_percent BETWEEN 1 AND 50", name=op.f("ck_live_shadow_configs_sample_valid")
        ),
        sa.CheckConstraint("daily_limit_usd > 0", name=op.f("ck_live_shadow_configs_limit_valid")),
        _project_fk("live_shadow_configs"),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_live_shadow_configs_policy_version_id_policy_versions",
        ),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_live_shadow_configs")),
    )
    op.create_table(
        "live_shadow_days",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("spent_usd", Money, nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        _project_fk("live_shadow_days"),
        sa.PrimaryKeyConstraint("project_id", "day", name=op.f("pk_live_shadow_days")),
    )
    op.create_table(
        "live_shadow_results",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("config_id", sa.Uuid(), nullable=False),
        sa.Column("policy_version_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("shadow_request_id", sa.String(length=64), nullable=True),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        sa.Column("streamed", sa.Boolean(), nullable=False),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("reason", sa.String(length=40), nullable=True),
        sa.Column("served_alias", sa.String(length=63), nullable=True),
        sa.Column("served_deployment_id", sa.Uuid(), nullable=True),
        sa.Column("served_succeeded", sa.Boolean(), nullable=False),
        sa.Column("served_latency_ms", sa.Integer(), nullable=True),
        sa.Column("served_cost_usd", Money, nullable=True),
        sa.Column("served_cost_uncertain", sa.Boolean(), nullable=False),
        sa.Column("shadow_alias", sa.String(length=63), nullable=True),
        sa.Column("shadow_deployment_id", sa.Uuid(), nullable=True),
        sa.Column("shadow_latency_ms", sa.Integer(), nullable=True),
        sa.Column("shadow_cost_usd", Money, nullable=True),
        sa.Column("shadow_cost_uncertain", sa.Boolean(), nullable=False),
        sa.Column("answers_match", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('succeeded', 'failed', 'skipped')",
            name=op.f("ck_live_shadow_results_outcome_valid"),
        ),
        _project_fk("live_shadow_results"),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_live_shadow_results_policy_version_id_policy_versions",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_live_shadow_results")),
    )
    op.create_index(
        "ix_live_shadow_results_project_id_created_at",
        "live_shadow_results",
        ["project_id", "created_at"],
    )
    _origins("'api', 'lab', 'shadow'")

    if op.get_context().dialect.name == "postgresql":
        op.execute(f"GRANT SELECT ON {', '.join(GATEWAY_READS)} TO {GATEWAY_ROLE}")
        op.execute(f"GRANT SELECT, INSERT ON {', '.join(GATEWAY_APPENDS)} TO {GATEWAY_ROLE}")
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE ON {', '.join(GATEWAY_UPDATES)} TO {GATEWAY_ROLE}"
        )


def downgrade() -> None:
    _origins("'api', 'lab'")
    # The gateway's grants on these tables go with them.
    op.drop_index("ix_live_shadow_results_project_id_created_at", table_name="live_shadow_results")
    op.drop_table("live_shadow_results")
    op.drop_table("live_shadow_days")
    op.drop_table("live_shadow_configs")
