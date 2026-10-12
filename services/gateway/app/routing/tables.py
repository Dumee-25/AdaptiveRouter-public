"""The slice of the control API's schema that routing reads and writes.

As for ``app/auth/tables.py``, the Alembic migrations in ``services/control_api``
are the source of truth and these definitions cover only the columns used here.
The Compose smoke test runs every query against the real migrated PostgreSQL
schema, which is what catches this drifting.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.auth.tables import metadata

# JSONB on PostgreSQL, plain JSON elsewhere (the tests run on SQLite).
JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

routing_policies = sa.Table(
    "routing_policies",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid),
    sa.Column("name", sa.String),
    sa.Column("active_version_id", sa.Uuid),
)

routing_policy_versions = sa.Table(
    "routing_policy_versions",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("policy_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("version", sa.Integer),
    sa.Column("document", JSONType),
    sa.Column("document_hash", sa.String),
)

evaluation_sets = sa.Table(
    "evaluation_sets",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid),
    sa.Column("name", sa.String),
    sa.Column("task_class", sa.String),
    sa.Column("version", sa.Integer),
    sa.Column("scoring_method", sa.String),
)

quality_gate_results = sa.Table(
    "quality_gate_results",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("evaluation_set_id", sa.Uuid),
    sa.Column("evaluation_set_version", sa.Integer),
    sa.Column("deployment_alias", sa.String),
    sa.Column("capability_version", sa.Integer),
    sa.Column("sample_count", sa.Integer),
    sa.Column("pass_rate", sa.Numeric(6, 5)),
    sa.Column("evaluated_at", sa.DateTime(timezone=True)),
)

output_token_stats = sa.Table(
    "output_token_stats",
    metadata,
    sa.Column("project_id", sa.Uuid, primary_key=True),
    sa.Column("task_class", sa.String, primary_key=True),
    # "" is the project and task class aggregate; otherwise a deployment alias.
    sa.Column("deployment_alias", sa.String, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("sample_count", sa.Integer),
    sa.Column("rolling_average", sa.Numeric(12, 3)),
    sa.Column("updated_at", sa.DateTime(timezone=True)),
)

routing_decisions = sa.Table(
    "routing_decisions",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("request_id", sa.String),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("policy_version_id", sa.Uuid),
    sa.Column("task_class", sa.String),
    sa.Column("strategy", sa.String),
    sa.Column("selected_alias", sa.String),
    sa.Column("reason", sa.String),
    sa.Column("schema_version", sa.Integer),
    sa.Column("candidate_snapshot", JSONType),
    sa.Column("margin", JSONType),
    sa.Column("evaluation_ms", sa.Numeric(10, 3)),
    sa.Column("created_at", sa.DateTime(timezone=True)),
)

shadow_decisions = sa.Table(
    "shadow_decisions",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("request_id", sa.String),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("shadow_policy_version_id", sa.Uuid),
    sa.Column("would_select_alias", sa.String),
    sa.Column("served_alias", sa.String),
    sa.Column("candidate_snapshot", JSONType),
    sa.Column("estimated_cost_usd", sa.Numeric(18, 8)),
    sa.Column("predicted_latency_ms", sa.Integer),
    sa.Column("evaluation_ms", sa.Numeric(10, 3)),
    sa.Column("created_at", sa.DateTime(timezone=True)),
)
