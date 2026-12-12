"""Tenax Lab: benchmark runs, evaluation items and runs, and the ledger's origin

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-12

Phase 6 (SPEC.md sections 10.7, 12.1 and 15; ADRs 0030 and 0031).

- ``benchmark_runs`` / ``benchmark_results``: a run compares policies over one
  workload, from one stored routing snapshot, and is labelled ``simulated``,
  ``replayed`` or ``live``. A result row is one sample under one policy; it holds
  metrics and a link to the ledger row of a live call, never content.
- ``evaluation_items``: an evaluation set's examples, each sealed for the Lab worker
  (only it holds the private key), kept apart from request telemetry and deleted when
  the set gets a new version or its items are purged.
- ``evaluation_runs`` / ``evaluation_run_items``: a run scores deployments on one set
  version; an item row holds its outcome, never the prompt or the answer.
- ``evaluation_sets`` gains its pass bar, the sealed instructions, a content digest
  and whether its examples are synthetic; ``quality_gate_results`` gains the run that
  produced it and whether it passed.
- ``inference_requests.origin``: ``api`` for an application's request, ``lab`` for a
  call Tenax Lab made. Lab calls are spend like any other, so they stay in the
  ledger, and Insights can tell them apart.
"""

from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _created_at() -> sa.Column[datetime]:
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
    with op.batch_alter_table("inference_requests") as batch:
        batch.add_column(
            sa.Column("origin", sa.String(length=10), server_default="api", nullable=False)
        )
        batch.create_check_constraint(
            op.f("ck_inference_requests_origin_valid"), "origin IN ('api', 'lab')"
        )

    with op.batch_alter_table("evaluation_sets") as batch:
        batch.add_column(sa.Column("pass_bar", sa.Numeric(6, 5), nullable=True))
        batch.add_column(sa.Column("min_samples", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column("synthetic", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch.add_column(sa.Column("instructions_sealed", sa.LargeBinary(), nullable=True))
        batch.add_column(sa.Column("content_digest", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("max_output_tokens", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("items_purged_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
        # Lab needs (org, project, id) to reference a set from tenant-scoped rows.
        batch.create_unique_constraint(
            "uq_evaluation_sets_org_id_project_id_id", ["org_id", "project_id", "id"]
        )

    op.create_table(
        "evaluation_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("evaluation_set_id", sa.Uuid(), nullable=False),
        sa.Column("set_version", sa.Integer(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("sealed", sa.LargeBinary(), nullable=False),
        # The input's length (not its content), so a run's spend can be bounded up front.
        sa.Column("input_chars", sa.Integer(), nullable=False),
        _created_at(),
        _project_fk("evaluation_items"),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "evaluation_set_id"],
            ["evaluation_sets.org_id", "evaluation_sets.project_id", "evaluation_sets.id"],
            name="fk_evaluation_items_evaluation_set_id_evaluation_sets",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evaluation_items")),
        sa.UniqueConstraint(
            "evaluation_set_id",
            "set_version",
            "ordinal",
            name="uq_evaluation_items_evaluation_set_id",
        ),
    )

    op.create_table(
        "evaluation_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("evaluation_set_id", sa.Uuid(), nullable=False),
        sa.Column("set_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        # [{deployment_id, alias, deployment_name, capability_version, model_id}]
        sa.Column("targets", JSONType, nullable=False),
        sa.Column("max_spend_usd", sa.Numeric(18, 8), nullable=False),
        sa.Column("spent_usd", sa.Numeric(18, 8), server_default="0", nullable=False),
        sa.Column("spent_uncertain", sa.Boolean(), server_default=sa.false(), nullable=False),
        # Per deployment: sample_count, passed_count, failed_count, error_count, pass_rate, passed
        sa.Column("summary", JSONType, nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        _created_at(),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        _project_fk("evaluation_runs"),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "evaluation_set_id"],
            ["evaluation_sets.org_id", "evaluation_sets.project_id", "evaluation_sets.id"],
            name="fk_evaluation_runs_evaluation_set_id_evaluation_sets",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by"], ["users.id"], name="fk_evaluation_runs_requested_by_users"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evaluation_runs")),
        sa.UniqueConstraint("org_id", "project_id", "id", name="uq_evaluation_runs_org_id"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name=op.f("ck_evaluation_runs_status_valid"),
        ),
    )
    op.create_index(
        "ix_evaluation_runs_status_created_at", "evaluation_runs", ["status", "created_at"]
    )
    op.create_index(
        "ix_evaluation_runs_evaluation_set_id_created_at",
        "evaluation_runs",
        ["evaluation_set_id", "created_at"],
    )

    op.create_table(
        "evaluation_run_items",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        # pass | fail | error
        sa.Column("outcome", sa.String(length=8), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        # The ledger row of the call (inference_requests.id), when one was made.
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(18, 8), nullable=True),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "run_id"],
            ["evaluation_runs.org_id", "evaluation_runs.project_id", "evaluation_runs.id"],
            name="fk_evaluation_run_items_run_id_evaluation_runs",
        ),
        sa.PrimaryKeyConstraint(
            "run_id", "deployment_id", "ordinal", name=op.f("pk_evaluation_run_items")
        ),
        sa.CheckConstraint(
            "outcome IN ('pass', 'fail', 'error')",
            name=op.f("ck_evaluation_run_items_outcome_valid"),
        ),
    )

    with op.batch_alter_table("quality_gate_results") as batch:
        batch.add_column(sa.Column("run_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("passed", sa.Boolean(), nullable=True))
        batch.add_column(sa.Column("error_count", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_quality_gate_results_run_id_evaluation_runs",
            "evaluation_runs",
            ["run_id"],
            ["id"],
        )

    op.create_table(
        "benchmark_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        # simulated | replayed | live
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        # The workload (simulated and live): fixture name, version and digest.
        sa.Column("workload_name", sa.String(length=100), nullable=True),
        sa.Column("workload_version", sa.Integer(), nullable=True),
        sa.Column("workload_digest", sa.String(length=64), nullable=True),
        # The recorded traffic (replayed): the window it was read from.
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seed", sa.BigInteger(), nullable=False),
        sa.Column("repetitions", sa.Integer(), nullable=False),
        # The policies compared, each with its document (frozen at creation).
        sa.Column("policies", JSONType, nullable=False),
        # adaptive_router.snapshots.RoutingSnapshotDocument, and its SHA-256.
        sa.Column("snapshot", JSONType, nullable=False),
        sa.Column("snapshot_digest", sa.String(length=64), nullable=False),
        # The samples' features (never content), frozen on the first execution.
        sa.Column("cases", JSONType, nullable=True),
        sa.Column("max_spend_usd", sa.Numeric(18, 8), nullable=True),
        sa.Column("spent_usd", sa.Numeric(18, 8), server_default="0", nullable=False),
        sa.Column("spent_uncertain", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("report", JSONType, nullable=True),
        sa.Column("results_digest", sa.String(length=64), nullable=True),
        sa.Column("decisions_digest", sa.String(length=64), nullable=True),
        sa.Column("rerun_of", sa.Uuid(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        _created_at(),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        _project_fk("benchmark_runs"),
        sa.ForeignKeyConstraint(
            ["requested_by"], ["users.id"], name="fk_benchmark_runs_requested_by_users"
        ),
        sa.ForeignKeyConstraint(
            ["rerun_of"], ["benchmark_runs.id"], name="fk_benchmark_runs_rerun_of_benchmark_runs"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_benchmark_runs")),
        sa.UniqueConstraint("org_id", "project_id", "id", name="uq_benchmark_runs_org_id"),
        sa.CheckConstraint(
            "kind IN ('simulated', 'replayed', 'live')", name=op.f("ck_benchmark_runs_kind_valid")
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name=op.f("ck_benchmark_runs_status_valid"),
        ),
    )
    op.create_index(
        "ix_benchmark_runs_status_created_at", "benchmark_runs", ["status", "created_at"]
    )
    op.create_index(
        "ix_benchmark_runs_project_id_created_at", "benchmark_runs", ["project_id", "created_at"]
    )

    op.create_table(
        "benchmark_results",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("policy_key", sa.String(length=40), nullable=False),
        sa.Column("sample", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        # The workload case (or recorded request) the sample is, and its repetition.
        sa.Column("case_id", sa.String(length=100), nullable=False),
        sa.Column("repetition", sa.Integer(), nullable=False),
        sa.Column("task_class", sa.String(length=32), nullable=False),
        sa.Column("selected_alias", sa.String(length=63), nullable=True),
        sa.Column("selection_reason", sa.String(length=64), nullable=True),
        # succeeded | failed | rejected (nothing eligible, or refused before any call) |
        # unknown (a replayed alternative route: only estimated, never observed)
        sa.Column("outcome", sa.String(length=10), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("served_alias", sa.String(length=63), nullable=True),
        sa.Column("served_deployment_id", sa.Uuid(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("fallback", sa.Boolean(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("ttfb_ms", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(18, 8), nullable=True),
        sa.Column("cost_uncertain", sa.Boolean(), nullable=False),
        sa.Column("quality_pass", sa.Boolean(), nullable=True),
        # simulated | estimated | measured: how this row's outcome is known.
        sa.Column("measurement", sa.String(length=10), nullable=False),
        # The ledger row of a live call or of the recorded request (trace link).
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "run_id"],
            ["benchmark_runs.org_id", "benchmark_runs.project_id", "benchmark_runs.id"],
            name="fk_benchmark_results_run_id_benchmark_runs",
        ),
        sa.PrimaryKeyConstraint(
            "run_id", "policy_key", "sample", name=op.f("pk_benchmark_results")
        ),
        sa.CheckConstraint(
            "outcome IN ('succeeded', 'failed', 'rejected', 'unknown')",
            name=op.f("ck_benchmark_results_outcome_valid"),
        ),
        sa.CheckConstraint(
            "measurement IN ('simulated', 'estimated', 'measured')",
            name=op.f("ck_benchmark_results_measurement_valid"),
        ),
    )


def downgrade() -> None:
    op.drop_table("benchmark_results")
    op.drop_index("ix_benchmark_runs_project_id_created_at", table_name="benchmark_runs")
    op.drop_index("ix_benchmark_runs_status_created_at", table_name="benchmark_runs")
    op.drop_table("benchmark_runs")
    with op.batch_alter_table("quality_gate_results") as batch:
        batch.drop_constraint("fk_quality_gate_results_run_id_evaluation_runs", type_="foreignkey")
        batch.drop_column("error_count")
        batch.drop_column("passed")
        batch.drop_column("run_id")
    op.drop_table("evaluation_run_items")
    op.drop_index("ix_evaluation_runs_evaluation_set_id_created_at", table_name="evaluation_runs")
    op.drop_index("ix_evaluation_runs_status_created_at", table_name="evaluation_runs")
    op.drop_table("evaluation_runs")
    op.drop_table("evaluation_items")
    with op.batch_alter_table("evaluation_sets") as batch:
        batch.drop_constraint("uq_evaluation_sets_org_id_project_id_id", type_="unique")
        batch.drop_column("updated_at")
        batch.drop_column("items_purged_at")
        batch.drop_column("max_output_tokens")
        batch.drop_column("content_digest")
        batch.drop_column("instructions_sealed")
        batch.drop_column("synthetic")
        batch.drop_column("min_samples")
        batch.drop_column("pass_bar")
    with op.batch_alter_table("inference_requests") as batch:
        batch.drop_constraint(op.f("ck_inference_requests_origin_valid"), type_="check")
        batch.drop_column("origin")
