"""provider accounts, deployments, aliases and the project catalog

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-13

Phase 3 (Tenax Connect): organizations register provider accounts with sealed
credentials and deployments with capability profiles and rate cards; projects
map their own aliases onto deployments. This replaces the gateway's catalog file.

``quality_gate_results`` and ``output_token_stats`` were keyed by the catalog
alias. They are re-keyed by deployment id, because a result is valid for a
deployment and capability version, not for whatever an alias points at. Both held
only Phase 2 development data (seeded synthetic results, and averages that
rebuild themselves from traffic), so they are recreated empty rather than
converted; the development seed repopulates the first.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _created_at() -> sa.Column[Any]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def _quality_gate_results(*, keyed_by_deployment: bool) -> None:
    columns: list[Any] = [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("evaluation_set_id", sa.Uuid(), nullable=False),
        sa.Column("evaluation_set_version", sa.Integer(), nullable=False),
    ]
    if keyed_by_deployment:
        columns.append(sa.Column("deployment_id", sa.Uuid(), nullable=False))
    else:
        columns.append(sa.Column("deployment_alias", sa.String(length=63), nullable=False))
    columns += [
        sa.Column("capability_version", sa.Integer(), nullable=False),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("pass_rate", sa.Numeric(precision=6, scale=5), nullable=False),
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
    ]
    if keyed_by_deployment:
        columns += [
            sa.ForeignKeyConstraint(
                ["org_id", "deployment_id"],
                ["deployments.org_id", "deployments.id"],
                name="fk_quality_gate_results_org_id_deployment_id_deployments",
            ),
            sa.UniqueConstraint(
                "evaluation_set_id",
                "evaluation_set_version",
                "deployment_id",
                "capability_version",
                name="uq_quality_gate_results_run",
            ),
        ]
    else:
        columns.append(
            sa.UniqueConstraint(
                "evaluation_set_id",
                "evaluation_set_version",
                "deployment_alias",
                "capability_version",
                name="uq_quality_gate_results_run",
            )
        )
    op.create_table("quality_gate_results", *columns)


def _output_token_stats(*, keyed_by_deployment: bool) -> None:
    key = (
        sa.Column("deployment_id", sa.Uuid(), nullable=False)
        if keyed_by_deployment
        else sa.Column("deployment_alias", sa.String(length=63), nullable=False)
    )
    key_name = "deployment_id" if keyed_by_deployment else "deployment_alias"
    op.create_table(
        "output_token_stats",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        key,
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("rolling_average", sa.Numeric(precision=12, scale=3), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_output_token_stats_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint(
            "project_id", "task_class", key_name, name=op.f("pk_output_token_stats")
        ),
    )


def upgrade() -> None:
    op.create_table(
        "provider_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("provider_type", sa.String(length=40), nullable=False),
        sa.Column("vendor", sa.String(length=32), nullable=False),
        sa.Column("base_url", sa.String(length=500), nullable=False),
        sa.Column("secret_sealed", sa.LargeBinary(), nullable=True),
        sa.Column("secret_key_id", sa.String(length=32), nullable=True),
        sa.Column("secret_last4", sa.String(length=4), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=60), nullable=True),
        sa.Column("credential_rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        _created_at(),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'failed', 'disabled')",
            name=op.f("ck_provider_accounts_status_valid"),
        ),
        sa.CheckConstraint(
            "provider_type IN ('openai_compatible')",
            name=op.f("ck_provider_accounts_provider_type_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name="fk_provider_accounts_org_id_organizations"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_provider_accounts_created_by_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provider_accounts")),
        sa.UniqueConstraint("org_id", "name", name="uq_provider_accounts_org_id_name"),
        sa.UniqueConstraint("org_id", "id", name="uq_provider_accounts_org_id_id"),
    )
    op.create_table(
        "deployments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("provider_account_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=63), nullable=False),
        sa.Column("model_id", sa.String(length=200), nullable=False),
        sa.Column("region", sa.String(length=32), nullable=True),
        sa.Column("region_verified", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("capability_version", sa.Integer(), nullable=False),
        sa.Column("connect_timeout_seconds", sa.Float(), nullable=True),
        sa.Column("first_byte_timeout_seconds", sa.Float(), nullable=True),
        sa.Column("stream_idle_timeout_seconds", sa.Float(), nullable=True),
        sa.Column("request_deadline_seconds", sa.Float(), nullable=True),
        sa.Column("latency_prior", JSONType, nullable=True),
        sa.Column("reliability_prior", sa.Float(), nullable=True),
        _created_at(),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "provider_account_id"],
            ["provider_accounts.org_id", "provider_accounts.id"],
            name="fk_deployments_org_id_provider_account_id_provider_accounts",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployments")),
        sa.UniqueConstraint("org_id", "name", name="uq_deployments_org_id_name"),
        sa.UniqueConstraint("org_id", "id", name="uq_deployments_org_id_id"),
    )
    op.create_table(
        "capability_profiles",
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("capabilities", JSONType, nullable=False),
        sa.Column("context_window", sa.Integer(), nullable=True),
        sa.Column("max_output_tokens", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=40), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_capability_profiles_org_id_deployment_id_deployments",
        ),
        sa.PrimaryKeyConstraint("deployment_id", "version", name=op.f("pk_capability_profiles")),
    )
    op.create_table(
        "rate_cards",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("input_per_million", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("output_per_million", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_rate_cards_org_id_deployment_id_deployments",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rate_cards")),
    )
    op.create_index(
        "ix_rate_cards_deployment_id_valid_from", "rate_cards", ["deployment_id", "valid_from"]
    )
    op.create_table(
        "model_aliases",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("alias", sa.String(length=63), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')", name=op.f("ck_model_aliases_status_valid")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_model_aliases_org_id_project_id_projects",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_aliases")),
        sa.UniqueConstraint("project_id", "alias", name="uq_model_aliases_project_id_alias"),
        sa.UniqueConstraint(
            "org_id", "project_id", "id", name="uq_model_aliases_org_id_project_id_id"
        ),
    )
    op.create_table(
        "alias_deployments",
        sa.Column("alias_id", sa.Uuid(), nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("approval_status", sa.String(length=20), nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "approval_status IN ('approved', 'pending', 'revoked')",
            name=op.f("ck_alias_deployments_approval_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "alias_id"],
            ["model_aliases.org_id", "model_aliases.project_id", "model_aliases.id"],
            name="fk_alias_deployments_org_id_project_id_alias_id_model_aliases",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_alias_deployments_org_id_deployment_id_deployments",
        ),
        sa.PrimaryKeyConstraint("alias_id", "deployment_id", name=op.f("pk_alias_deployments")),
    )
    op.create_table(
        "deployment_health",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=60), nullable=True),
        sa.CheckConstraint(
            "status IN ('ok', 'failed')", name=op.f("ck_deployment_health_status_valid")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_deployment_health_org_id_deployment_id_deployments",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployment_health")),
    )
    op.create_index(
        "ix_deployment_health_deployment_id_checked_at",
        "deployment_health",
        ["deployment_id", "checked_at"],
    )

    # Evidence is keyed by deployment now: recreate both tables (see the docstring).
    op.drop_table("output_token_stats")
    op.drop_table("quality_gate_results")
    _quality_gate_results(keyed_by_deployment=True)
    _output_token_stats(keyed_by_deployment=True)

    op.add_column(
        "routing_decisions", sa.Column("selected_deployment_id", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "shadow_decisions", sa.Column("would_select_deployment_id", sa.Uuid(), nullable=True)
    )
    op.add_column("shadow_decisions", sa.Column("served_deployment_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("shadow_decisions") as batch:
        batch.drop_column("served_deployment_id")
        batch.drop_column("would_select_deployment_id")
    with op.batch_alter_table("routing_decisions") as batch:
        batch.drop_column("selected_deployment_id")

    op.drop_table("output_token_stats")
    op.drop_table("quality_gate_results")
    _quality_gate_results(keyed_by_deployment=False)
    _output_token_stats(keyed_by_deployment=False)

    op.drop_index("ix_deployment_health_deployment_id_checked_at", table_name="deployment_health")
    op.drop_table("deployment_health")
    op.drop_table("alias_deployments")
    op.drop_table("model_aliases")
    op.drop_index("ix_rate_cards_deployment_id_valid_from", table_name="rate_cards")
    op.drop_table("rate_cards")
    op.drop_table("capability_profiles")
    op.drop_table("deployments")
    op.drop_table("provider_accounts")
