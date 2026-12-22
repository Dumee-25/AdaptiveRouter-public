"""The slice of the control API's schema that routing reads and writes.

As for ``app/auth/tables.py``, the Alembic migrations in ``services/control_api``
are the source of truth and these definitions cover only the columns used here.
The Compose smoke test runs every query against the real migrated PostgreSQL
schema, which is what catches this drifting.
"""

import uuid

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

# A candidate version on a share of a policy's requests (ADR 0046). Read only.
policy_canaries = sa.Table(
    "policy_canaries",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid),
    sa.Column("policy_id", sa.Uuid),
    sa.Column("baseline_version_id", sa.Uuid),
    sa.Column("candidate_version_id", sa.Uuid),
    sa.Column("percent", sa.Integer),
    sa.Column("status", sa.String),
    sa.Column("checked_at", sa.DateTime(timezone=True)),
)

# Approved extra calls for a shadow policy's choice (ADR 0047).
live_shadow_configs = sa.Table(
    "live_shadow_configs",
    metadata,
    sa.Column("project_id", sa.Uuid, primary_key=True),
    sa.Column("id", sa.Uuid),
    sa.Column("policy_version_id", sa.Uuid),
    sa.Column("sample_percent", sa.Integer),
    sa.Column("daily_limit_usd", sa.Numeric(18, 8)),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
)

live_shadow_days = sa.Table(
    "live_shadow_days",
    metadata,
    sa.Column("project_id", sa.Uuid, primary_key=True),
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("spent_usd", sa.Numeric(18, 8)),
    sa.Column("calls", sa.Integer),
    sa.Column("updated_at", sa.DateTime(timezone=True)),
)

live_shadow_results = sa.Table(
    "live_shadow_results",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("config_id", sa.Uuid),
    sa.Column("policy_version_id", sa.Uuid),
    sa.Column("request_id", sa.String),
    sa.Column("shadow_request_id", sa.String),
    sa.Column("task_class", sa.String),
    sa.Column("streamed", sa.Boolean),
    sa.Column("outcome", sa.String),
    sa.Column("reason", sa.String),
    sa.Column("served_alias", sa.String),
    sa.Column("served_deployment_id", sa.Uuid),
    sa.Column("served_succeeded", sa.Boolean),
    sa.Column("served_latency_ms", sa.Integer),
    sa.Column("served_cost_usd", sa.Numeric(18, 8)),
    sa.Column("served_cost_uncertain", sa.Boolean),
    sa.Column("shadow_alias", sa.String),
    sa.Column("shadow_deployment_id", sa.Uuid),
    sa.Column("shadow_latency_ms", sa.Integer),
    sa.Column("shadow_cost_usd", sa.Numeric(18, 8)),
    sa.Column("shadow_cost_uncertain", sa.Boolean),
    sa.Column("answers_match", sa.Boolean),
    sa.Column("created_at", sa.DateTime(timezone=True)),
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
    sa.Column("deployment_id", sa.Uuid),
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
    # The nil UUID is the project and task class aggregate; otherwise a deployment.
    sa.Column("deployment_id", sa.Uuid, primary_key=True),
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
    sa.Column("selected_deployment_id", sa.Uuid),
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
    sa.Column("would_select_deployment_id", sa.Uuid),
    sa.Column("served_alias", sa.String),
    sa.Column("served_deployment_id", sa.Uuid),
    sa.Column("candidate_snapshot", JSONType),
    sa.Column("estimated_cost_usd", sa.Numeric(18, 8)),
    sa.Column("predicted_latency_ms", sa.Integer),
    sa.Column("evaluation_ms", sa.Numeric(10, 3)),
    sa.Column("created_at", sa.DateTime(timezone=True)),
)

# --- the catalog (Phase 3): provider accounts, deployments, project aliases ---------------

# The aggregate row of output_token_stats uses this deployment id.
AGGREGATE_DEPLOYMENT_ID = uuid.UUID(int=0)

provider_accounts = sa.Table(
    "provider_accounts",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("name", sa.String),
    sa.Column("provider_type", sa.String),
    sa.Column("vendor", sa.String),
    sa.Column("base_url", sa.String),
    sa.Column("secret_sealed", sa.LargeBinary),
    sa.Column("status", sa.String),
)

deployments = sa.Table(
    "deployments",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("provider_account_id", sa.Uuid),
    sa.Column("name", sa.String),
    sa.Column("model_id", sa.String),
    sa.Column("region", sa.String),
    sa.Column("region_verified", sa.Boolean),
    sa.Column("enabled", sa.Boolean),
    sa.Column("capability_version", sa.Integer),
    sa.Column("connect_timeout_seconds", sa.Float),
    sa.Column("first_byte_timeout_seconds", sa.Float),
    sa.Column("stream_idle_timeout_seconds", sa.Float),
    sa.Column("request_deadline_seconds", sa.Float),
    sa.Column("latency_prior", JSONType),
    sa.Column("reliability_prior", sa.Float),
    # Phase 4: capacity. None means the gateway's default ceiling, never unlimited.
    sa.Column("max_concurrency", sa.Integer),
    sa.Column("rate_limit_rpm", sa.Integer),
)

capability_profiles = sa.Table(
    "capability_profiles",
    metadata,
    sa.Column("deployment_id", sa.Uuid, primary_key=True),
    sa.Column("version", sa.Integer, primary_key=True),
    sa.Column("capabilities", JSONType),
    sa.Column("context_window", sa.Integer),
    sa.Column("max_output_tokens", sa.Integer),
)

rate_cards = sa.Table(
    "rate_cards",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("deployment_id", sa.Uuid),
    sa.Column("currency", sa.String),
    sa.Column("input_per_million", sa.Numeric(18, 6)),
    sa.Column("output_per_million", sa.Numeric(18, 6)),
    sa.Column("source", sa.String),
    sa.Column("verified", sa.Boolean),
    sa.Column("valid_from", sa.Date),
    sa.Column("created_at", sa.DateTime(timezone=True)),
)

model_aliases = sa.Table(
    "model_aliases",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("alias", sa.String),
    sa.Column("status", sa.String),
)

alias_deployments = sa.Table(
    "alias_deployments",
    metadata,
    sa.Column("alias_id", sa.Uuid, primary_key=True),
    sa.Column("deployment_id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("priority", sa.Integer),
    sa.Column("approval_status", sa.String),
)
