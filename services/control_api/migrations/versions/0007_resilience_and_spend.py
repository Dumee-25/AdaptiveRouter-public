"""requests, attempts, usage and cost; budgets and reservations; limits; Anthropic accounts

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10

Phase 4 (resilience and governed spend, SPEC.md sections 8, 12 and 14):

- ``inference_requests`` and ``upstream_attempts`` record every governed request
  and each attempt it made (including the ones skipped because a circuit was open
  or capacity was full). ``usage_observations`` and ``cost_observations`` record
  what each attempt used and cost, with provenance: reported by the provider, or
  an upper bound when the usage is not known.
- ``budget_accounts`` are a project's daily or monthly limits, hard or soft.
  ``budget_periods`` hold one counter row per budget and period (settled spend,
  the part of it that is an upper bound, and open reservations), so admission is a
  single conditional update. ``budget_reservations`` are the per-attempt holds,
  with an expiry so a crashed gateway's holds are reconciled, never leaked.
- Virtual keys get optional RPM, TPM and concurrency limits, and deployments an
  optional concurrency ceiling and provider rate cap. The live counters are in
  Redis; these columns are their configuration.
- Provider accounts may now use the native Anthropic Messages adapter.

``routing_decisions.request_id`` keeps no foreign key to ``inference_requests``:
decisions recorded before this revision have no request row, and stored
decisions are never rewritten.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
Money = sa.Numeric(precision=18, scale=8)


def _created_at() -> sa.Column[Any]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def _project_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["org_id", "project_id"],
        ["projects.org_id", "projects.id"],
        name=f"fk_{table}_org_id_project_id_projects",
    )


def upgrade() -> None:
    # --- provider types ---------------------------------------------------------------
    with op.batch_alter_table("provider_accounts") as batch:
        batch.drop_constraint(op.f("ck_provider_accounts_provider_type_valid"), type_="check")
        batch.create_check_constraint(
            op.f("ck_provider_accounts_provider_type_valid"),
            "provider_type IN ('openai_compatible', 'anthropic')",
        )

    # --- limits -----------------------------------------------------------------------
    with op.batch_alter_table("virtual_api_keys") as batch:
        batch.add_column(sa.Column("rate_limit_rpm", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("rate_limit_tpm", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("max_concurrent_requests", sa.Integer(), nullable=True))
        for column in ("rate_limit_rpm", "rate_limit_tpm", "max_concurrent_requests"):
            batch.create_check_constraint(
                op.f(f"ck_virtual_api_keys_{column}_positive"), f"{column} IS NULL OR {column} > 0"
            )
    with op.batch_alter_table("deployments") as batch:
        batch.add_column(sa.Column("max_concurrency", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("rate_limit_rpm", sa.Integer(), nullable=True))
        for column in ("max_concurrency", "rate_limit_rpm"):
            batch.create_check_constraint(
                op.f(f"ck_deployments_{column}_positive"), f"{column} IS NULL OR {column} > 0"
            )

    # --- requests and attempts --------------------------------------------------------
    op.create_table(
        "inference_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=True),
        sa.Column("policy_version_id", sa.Uuid(), nullable=True),
        sa.Column("requested_model", sa.String(length=100), nullable=False),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        sa.Column("streamed", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("served_alias", sa.String(length=63), nullable=True),
        sa.Column("served_deployment_id", sa.Uuid(), nullable=True),
        sa.Column("cost_usd", Money, nullable=True),
        sa.Column("cost_uncertain", sa.Boolean(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        _created_at(),
        sa.CheckConstraint(
            "status IN ('in_progress', 'succeeded', 'failed', 'rejected', 'interrupted', "
            "'cancelled')",
            name=op.f("ck_inference_requests_status_valid"),
        ),
        _project_fk("inference_requests"),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_inference_requests_policy_version_id_routing_policy_versions",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inference_requests")),
        sa.UniqueConstraint("request_id", name="uq_inference_requests_request_id"),
        sa.UniqueConstraint("project_id", "id", name="uq_inference_requests_project_id_id"),
    )
    op.create_index(
        "ix_inference_requests_project_id_started_at",
        "inference_requests",
        ["project_id", "started_at"],
    )

    op.create_table(
        "upstream_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("alias", sa.String(length=63), nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("error_type", sa.String(length=40), nullable=True),
        sa.Column("usage_status", sa.String(length=12), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_byte_ms", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        _created_at(),
        sa.CheckConstraint(
            "kind IN ('initial', 'retry', 'fallback')", name=op.f("ck_upstream_attempts_kind_valid")
        ),
        sa.CheckConstraint(
            "outcome IN ('succeeded', 'failed', 'interrupted', 'cancelled', 'skipped')",
            name=op.f("ck_upstream_attempts_outcome_valid"),
        ),
        sa.CheckConstraint(
            "usage_status IN ('reported', 'uncertain', 'none')",
            name=op.f("ck_upstream_attempts_usage_status_valid"),
        ),
        _project_fk("upstream_attempts"),
        sa.ForeignKeyConstraint(
            ["project_id", "request_id"],
            ["inference_requests.project_id", "inference_requests.id"],
            name="fk_upstream_attempts_project_id_request_id_inference_requests",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_upstream_attempts")),
        sa.UniqueConstraint(
            "request_id", "ordinal", name="uq_upstream_attempts_request_id_ordinal"
        ),
        sa.UniqueConstraint("project_id", "id", name="uq_upstream_attempts_project_id_id"),
    )

    op.create_table(
        "usage_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.String(length=12), nullable=False),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('provider_reported', 'gateway_upper_bound')",
            name=op.f("ck_usage_observations_source_valid"),
        ),
        sa.CheckConstraint(
            "confidence IN ('reported', 'upper_bound')",
            name=op.f("ck_usage_observations_confidence_valid"),
        ),
        _project_fk("usage_observations"),
        sa.ForeignKeyConstraint(
            ["project_id", "attempt_id"],
            ["upstream_attempts.project_id", "upstream_attempts.id"],
            name="fk_usage_observations_project_id_attempt_id_upstream_attempts",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_observations")),
        sa.UniqueConstraint("attempt_id", name="uq_usage_observations_attempt_id"),
    )

    op.create_table(
        "cost_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("rate_card_id", sa.Uuid(), nullable=True),
        sa.Column("amount_usd", Money, nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("uncertain", sa.Boolean(), nullable=False),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("currency = 'USD'", name=op.f("ck_cost_observations_currency_usd")),
        sa.CheckConstraint(
            "source IN ('calculated_from_reported_usage', 'reservation_upper_bound')",
            name=op.f("ck_cost_observations_source_valid"),
        ),
        sa.CheckConstraint("amount_usd >= 0", name=op.f("ck_cost_observations_amount_usd_valid")),
        _project_fk("cost_observations"),
        sa.ForeignKeyConstraint(
            ["project_id", "attempt_id"],
            ["upstream_attempts.project_id", "upstream_attempts.id"],
            name="fk_cost_observations_project_id_attempt_id_upstream_attempts",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cost_observations")),
        sa.UniqueConstraint("attempt_id", name="uq_cost_observations_attempt_id"),
    )
    op.create_index(
        "ix_cost_observations_project_id_observed_at",
        "cost_observations",
        ["project_id", "observed_at"],
    )

    # --- budgets ----------------------------------------------------------------------
    op.create_table(
        "budget_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("period", sa.String(length=10), nullable=False),
        sa.Column("limit_usd", Money, nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("limit_mode", sa.String(length=10), nullable=False),
        sa.Column("alert_threshold_percent", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        _created_at(),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "period IN ('daily', 'monthly')", name=op.f("ck_budget_accounts_period_valid")
        ),
        sa.CheckConstraint(
            "limit_mode IN ('hard', 'soft')", name=op.f("ck_budget_accounts_limit_mode_valid")
        ),
        sa.CheckConstraint("currency = 'USD'", name=op.f("ck_budget_accounts_currency_usd")),
        sa.CheckConstraint("limit_usd > 0", name=op.f("ck_budget_accounts_limit_usd_positive")),
        sa.CheckConstraint(
            "alert_threshold_percent BETWEEN 1 AND 100",
            name=op.f("ck_budget_accounts_alert_threshold_percent_valid"),
        ),
        _project_fk("budget_accounts"),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_budget_accounts_created_by_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_accounts")),
        sa.UniqueConstraint("project_id", "period", name="uq_budget_accounts_project_id_period"),
        sa.UniqueConstraint("project_id", "id", name="uq_budget_accounts_project_id_id"),
    )

    op.create_table(
        "budget_periods",
        sa.Column("budget_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("spent_usd", Money, nullable=False),
        sa.Column("uncertain_usd", Money, nullable=False),
        sa.Column("reserved_usd", Money, nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _project_fk("budget_periods"),
        sa.ForeignKeyConstraint(
            ["project_id", "budget_id"],
            ["budget_accounts.project_id", "budget_accounts.id"],
            name="fk_budget_periods_project_id_budget_id_budget_accounts",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("budget_id", "period_start", name=op.f("pk_budget_periods")),
    )

    op.create_table(
        "budget_reservations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_ordinal", sa.Integer(), nullable=False),
        sa.Column("reserved_usd", Money, nullable=False),
        sa.Column("settled_usd", Money, nullable=True),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("allocations", JSONType, nullable=False),
        _created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('reserved', 'settled', 'expired')",
            name=op.f("ck_budget_reservations_state_valid"),
        ),
        sa.CheckConstraint(
            "reserved_usd >= 0", name=op.f("ck_budget_reservations_reserved_usd_valid")
        ),
        _project_fk("budget_reservations"),
        sa.ForeignKeyConstraint(
            ["project_id", "request_id"],
            ["inference_requests.project_id", "inference_requests.id"],
            name="fk_budget_reservations_project_id_request_id_inference_requests",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_reservations")),
    )
    op.create_index(
        "ix_budget_reservations_state_expires_at",
        "budget_reservations",
        ["state", "expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_budget_reservations_state_expires_at", table_name="budget_reservations")
    op.drop_table("budget_reservations")
    op.drop_table("budget_periods")
    op.drop_table("budget_accounts")
    op.drop_index("ix_cost_observations_project_id_observed_at", table_name="cost_observations")
    op.drop_table("cost_observations")
    op.drop_table("usage_observations")
    op.drop_table("upstream_attempts")
    op.drop_index("ix_inference_requests_project_id_started_at", table_name="inference_requests")
    op.drop_table("inference_requests")

    with op.batch_alter_table("deployments") as batch:
        for column in ("rate_limit_rpm", "max_concurrency"):
            batch.drop_constraint(op.f(f"ck_deployments_{column}_positive"), type_="check")
            batch.drop_column(column)
    with op.batch_alter_table("virtual_api_keys") as batch:
        for column in ("max_concurrent_requests", "rate_limit_tpm", "rate_limit_rpm"):
            batch.drop_constraint(op.f(f"ck_virtual_api_keys_{column}_positive"), type_="check")
            batch.drop_column(column)

    # Downgrading with Anthropic accounts present fails here, by design: delete them first.
    with op.batch_alter_table("provider_accounts") as batch:
        batch.drop_constraint(op.f("ck_provider_accounts_provider_type_valid"), type_="check")
        batch.create_check_constraint(
            op.f("ck_provider_accounts_provider_type_valid"),
            "provider_type IN ('openai_compatible')",
        )
