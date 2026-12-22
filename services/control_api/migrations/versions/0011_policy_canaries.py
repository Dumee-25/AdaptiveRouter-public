"""Policy canaries: a candidate version on a share of real traffic, with guardrails

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-22

Phase 8 (SPEC.md section 7.9 step 6 and section 19; ADR 0046).

- ``policy_canaries``: one row per canary of a policy. It names two published versions
  (the baseline is the policy's active one), the candidate's share of requests, its
  guardrails and how it ended. A policy has at most one running canary.
- ``inference_requests.canary_id`` and ``canary_arm``: which canary a request was part
  of and which arm served it. Both or neither.

The gateway reads ``policy_canaries`` with the policy pointer it already reads, so it
is granted SELECT here (ADR 0032).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GATEWAY_ROLE = "tenax_gateway"
GATEWAY_READS = ("policy_canaries",)

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "policy_canaries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("policy_id", sa.Uuid(), nullable=False),
        sa.Column("baseline_version_id", sa.Uuid(), nullable=False),
        sa.Column("candidate_version_id", sa.Uuid(), nullable=False),
        sa.Column("percent", sa.Integer(), nullable=False),
        sa.Column("guardrails", JSONType, nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("stage_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evaluation", JSONType, nullable=True),
        sa.Column("end_reason", sa.String(length=40), nullable=True),
        sa.Column("started_by", sa.String(length=200), nullable=False),
        sa.Column("ended_by", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "percent BETWEEN 1 AND 50", name=op.f("ck_policy_canaries_percent_valid")
        ),
        sa.CheckConstraint(
            "status IN ('running', 'promoted', 'rolled_back', 'stopped')",
            name=op.f("ck_policy_canaries_status_valid"),
        ),
        sa.CheckConstraint(
            "(status = 'running') = (ended_at IS NULL)",
            name=op.f("ck_policy_canaries_ended_when_not_running"),
        ),
        sa.CheckConstraint(
            "baseline_version_id <> candidate_version_id",
            name=op.f("ck_policy_canaries_two_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_policy_canaries_org_id_project_id_projects",
        ),
        sa.ForeignKeyConstraint(
            ["policy_id", "project_id"],
            ["routing_policies.id", "routing_policies.project_id"],
            name="fk_policy_canaries_policy_id_project_id_policies",
        ),
        sa.ForeignKeyConstraint(
            ["baseline_version_id"],
            ["routing_policy_versions.id"],
            name="fk_policy_canaries_baseline_version_id_policy_versions",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_version_id"],
            ["routing_policy_versions.id"],
            name="fk_policy_canaries_candidate_version_id_policy_versions",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_policy_canaries")),
        sa.UniqueConstraint("project_id", "id", name="uq_policy_canaries_project_id_id"),
    )
    op.create_index(
        "uq_policy_canaries_one_running",
        "policy_canaries",
        ["policy_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )

    with op.batch_alter_table("inference_requests") as batch:
        batch.add_column(sa.Column("canary_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("canary_arm", sa.String(length=10), nullable=True))
        batch.create_check_constraint(
            op.f("ck_inference_requests_canary_arm_valid"),
            "canary_arm IN ('baseline', 'candidate')",
        )
        batch.create_check_constraint(
            op.f("ck_inference_requests_canary_whole"),
            "(canary_id IS NULL) = (canary_arm IS NULL)",
        )
        batch.create_foreign_key(
            "fk_inference_requests_project_id_canary_id_policy_canaries",
            "policy_canaries",
            ["project_id", "canary_id"],
            ["project_id", "id"],
        )
    op.create_index(
        "ix_inference_requests_canary_id_started_at",
        "inference_requests",
        ["canary_id", "started_at"],
        postgresql_where=sa.text("canary_id IS NOT NULL"),
        sqlite_where=sa.text("canary_id IS NOT NULL"),
    )

    if op.get_context().dialect.name == "postgresql":
        op.execute(f"GRANT SELECT ON {', '.join(GATEWAY_READS)} TO {GATEWAY_ROLE}")


def downgrade() -> None:
    op.drop_index("ix_inference_requests_canary_id_started_at", table_name="inference_requests")
    with op.batch_alter_table("inference_requests") as batch:
        batch.drop_constraint(
            "fk_inference_requests_project_id_canary_id_policy_canaries", type_="foreignkey"
        )
        batch.drop_constraint(op.f("ck_inference_requests_canary_whole"), type_="check")
        batch.drop_constraint(op.f("ck_inference_requests_canary_arm_valid"), type_="check")
        batch.drop_column("canary_arm")
        batch.drop_column("canary_id")
    # The gateway's grant on the table goes with it.
    op.drop_index("uq_policy_canaries_one_running", table_name="policy_canaries")
    op.drop_table("policy_canaries")
