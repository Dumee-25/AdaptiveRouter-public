"""routing policies, quality evidence and routing decisions

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-12

Phase 2 (AdaptiveRouter v1): versioned policies, the seeded quality-gate
evidence Lab will later produce, observed output-token statistics, and the
persisted routing and shadow decisions. Constraint names are explicit so they
match the naming convention on ``Base.metadata``.

``routing_policy_versions`` rows are immutable. On PostgreSQL a trigger refuses
UPDATE and DELETE, because the gateway caches versions by id forever and relies
on that.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _created_at() -> sa.Column[Any]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "routing_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=63), nullable=False),
        sa.Column("active_version_id", sa.Uuid(), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_routing_policies_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routing_policies")),
        sa.UniqueConstraint("project_id", "name", name="uq_routing_policies_project_id_name"),
        sa.UniqueConstraint("id", "project_id", name="uq_routing_policies_id_project_id"),
    )
    op.create_table(
        "routing_policy_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("policy_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("document", JSONType, nullable=False),
        sa.Column("document_hash", sa.String(length=64), nullable=False),
        sa.Column("published_by", sa.String(length=200), nullable=False),
        sa.Column(
            "published_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["policy_id", "project_id"],
            ["routing_policies.id", "routing_policies.project_id"],
            name="fk_policy_versions_policy_id_project_id_policies",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_policy_versions_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routing_policy_versions")),
        sa.UniqueConstraint(
            "policy_id", "version", name="uq_routing_policy_versions_policy_id_version"
        ),
    )

    # The two circular references, now that both sides exist.
    with op.batch_alter_table("routing_policies") as batch:
        batch.create_foreign_key(
            "fk_routing_policies_active_version_id_routing_policy_versions",
            "routing_policy_versions",
            ["active_version_id"],
            ["id"],
        )
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("default_policy_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("shadow_policy_version_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "fk_projects_default_policy_id_routing_policies",
            "routing_policies",
            ["default_policy_id"],
            ["id"],
        )
        batch.create_foreign_key(
            "fk_projects_shadow_policy_version_id_routing_policy_versions",
            "routing_policy_versions",
            ["shadow_policy_version_id"],
            ["id"],
        )

    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=True),
        sa.Column("actor", sa.String(length=200), nullable=False),
        sa.Column("event", sa.String(length=100), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column(
            "occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("metadata", JSONType, nullable=False),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name="fk_audit_events_org_id_organizations"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
    )

    op.create_table(
        "evaluation_sets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("scoring_method", sa.String(length=32), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_evaluation_sets_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evaluation_sets")),
        sa.UniqueConstraint("project_id", "name", name="uq_evaluation_sets_project_id_name"),
    )
    op.create_table(
        "quality_gate_results",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("evaluation_set_id", sa.Uuid(), nullable=False),
        sa.Column("evaluation_set_version", sa.Integer(), nullable=False),
        sa.Column("deployment_alias", sa.String(length=63), nullable=False),
        sa.Column("capability_version", sa.Integer(), nullable=False),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("pass_rate", sa.Numeric(6, 5), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.ForeignKeyConstraint(
            ["evaluation_set_id"],
            ["evaluation_sets.id"],
            name="fk_quality_gate_results_evaluation_set_id_evaluation_sets",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_quality_gate_results_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quality_gate_results")),
        sa.UniqueConstraint(
            "evaluation_set_id",
            "evaluation_set_version",
            "deployment_alias",
            "capability_version",
            name="uq_quality_gate_results_run",
        ),
    )

    op.create_table(
        "output_token_stats",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        sa.Column("deployment_alias", sa.String(length=63), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("rolling_average", sa.Numeric(12, 3), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_output_token_stats_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint(
            "project_id", "task_class", "deployment_alias", name=op.f("pk_output_token_stats")
        ),
    )

    op.create_table(
        "routing_decisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("policy_version_id", sa.Uuid(), nullable=True),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        sa.Column("strategy", sa.String(length=40), nullable=False),
        sa.Column("selected_alias", sa.String(length=63), nullable=True),
        sa.Column("reason", sa.String(length=60), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("candidate_snapshot", JSONType, nullable=False),
        sa.Column("margin", JSONType, nullable=True),
        sa.Column("evaluation_ms", sa.Numeric(10, 3), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_routing_decisions_org_id_project_id_projects",
        ),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_routing_decisions_policy_version_id_routing_policy_versions",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routing_decisions")),
        sa.UniqueConstraint("request_id", name="uq_routing_decisions_request_id"),
    )
    op.create_index(
        "ix_routing_decisions_project_id_created_at",
        "routing_decisions",
        ["project_id", "created_at"],
    )
    op.create_table(
        "shadow_decisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("shadow_policy_version_id", sa.Uuid(), nullable=False),
        sa.Column("would_select_alias", sa.String(length=63), nullable=True),
        sa.Column("served_alias", sa.String(length=63), nullable=True),
        sa.Column("candidate_snapshot", JSONType, nullable=False),
        sa.Column("estimated_cost_usd", sa.Numeric(18, 8), nullable=True),
        sa.Column("predicted_latency_ms", sa.Integer(), nullable=True),
        sa.Column("evaluation_ms", sa.Numeric(10, 3), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_shadow_decisions_org_id_project_id_projects",
        ),
        sa.ForeignKeyConstraint(
            ["shadow_policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_shadow_decisions_policy_version_id_policy_versions",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shadow_decisions")),
        sa.UniqueConstraint("request_id", name="uq_shadow_decisions_request_id"),
    )
    op.create_index(
        "ix_shadow_decisions_project_id_created_at",
        "shadow_decisions",
        ["project_id", "created_at"],
    )

    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE FUNCTION routing_policy_versions_immutable() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'routing_policy_versions rows are immutable (SPEC.md 9.1)';
            END;
            $$ LANGUAGE plpgsql
            """
        )
        op.execute(
            """
            CREATE TRIGGER routing_policy_versions_immutable
            BEFORE UPDATE OR DELETE ON routing_policy_versions
            FOR EACH ROW EXECUTE FUNCTION routing_policy_versions_immutable()
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS routing_policy_versions_immutable ON routing_policy_versions"
        )
        op.execute("DROP FUNCTION IF EXISTS routing_policy_versions_immutable()")

    op.drop_index("ix_shadow_decisions_project_id_created_at", table_name="shadow_decisions")
    op.drop_table("shadow_decisions")
    op.drop_index("ix_routing_decisions_project_id_created_at", table_name="routing_decisions")
    op.drop_table("routing_decisions")
    op.drop_table("output_token_stats")
    op.drop_table("quality_gate_results")
    op.drop_table("evaluation_sets")
    op.drop_table("audit_events")

    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint(
            "fk_projects_shadow_policy_version_id_routing_policy_versions", type_="foreignkey"
        )
        batch.drop_constraint("fk_projects_default_policy_id_routing_policies", type_="foreignkey")
        batch.drop_column("shadow_policy_version_id")
        batch.drop_column("default_policy_id")
    with op.batch_alter_table("routing_policies") as batch:
        batch.drop_constraint(
            "fk_routing_policies_active_version_id_routing_policy_versions", type_="foreignkey"
        )
    op.drop_table("routing_policy_versions")
    op.drop_table("routing_policies")
