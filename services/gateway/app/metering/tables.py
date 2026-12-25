"""The slice of the control API's schema that metering and budgets write.

As for ``app/auth/tables.py`` and ``app/routing/tables.py``, the Alembic
migrations in ``services/control_api`` (here, revision 0007) are the source of
truth, and these definitions cover only the columns the gateway uses. The Compose
smoke test reads what the gateway wrote back from the real PostgreSQL schema.
"""

import sqlalchemy as sa

from app.auth.tables import metadata
from app.routing.tables import JSONType

Money = sa.Numeric(18, 8)

inference_requests = sa.Table(
    "inference_requests",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("request_id", sa.String),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("key_id", sa.Uuid),
    sa.Column("policy_version_id", sa.Uuid),
    sa.Column("requested_model", sa.String),
    sa.Column("task_class", sa.String),
    sa.Column("streamed", sa.Boolean),
    sa.Column("origin", sa.String),
    sa.Column("canary_id", sa.Uuid),
    sa.Column("canary_arm", sa.String),
    sa.Column("status", sa.String),
    sa.Column("error_code", sa.String),
    sa.Column("attempt_count", sa.Integer),
    sa.Column("served_alias", sa.String),
    sa.Column("served_deployment_id", sa.Uuid),
    sa.Column("cost_usd", Money),
    sa.Column("cost_uncertain", sa.Boolean),
    sa.Column("started_at", sa.DateTime(timezone=True)),
    sa.Column("ended_at", sa.DateTime(timezone=True)),
    sa.Column("duration_ms", sa.Integer),
)

upstream_attempts = sa.Table(
    "upstream_attempts",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("request_id", sa.Uuid),
    sa.Column("ordinal", sa.Integer),
    sa.Column("kind", sa.String),
    sa.Column("outcome", sa.String),
    sa.Column("alias", sa.String),
    sa.Column("deployment_id", sa.Uuid),
    sa.Column("provider", sa.String),
    sa.Column("response_status", sa.Integer),
    sa.Column("error_type", sa.String),
    sa.Column("usage_status", sa.String),
    sa.Column("started_at", sa.DateTime(timezone=True)),
    sa.Column("ended_at", sa.DateTime(timezone=True)),
    sa.Column("first_byte_ms", sa.Integer),
    sa.Column("duration_ms", sa.Integer),
)

usage_observations = sa.Table(
    "usage_observations",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("attempt_id", sa.Uuid),
    sa.Column("input_tokens", sa.Integer),
    sa.Column("output_tokens", sa.Integer),
    sa.Column("total_tokens", sa.Integer),
    sa.Column("source", sa.String),
    sa.Column("confidence", sa.String),
    sa.Column("observed_at", sa.DateTime(timezone=True)),
)

cost_observations = sa.Table(
    "cost_observations",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("attempt_id", sa.Uuid),
    sa.Column("rate_card_id", sa.Uuid),
    sa.Column("amount_usd", Money),
    sa.Column("currency", sa.String),
    sa.Column("source", sa.String),
    sa.Column("uncertain", sa.Boolean),
    sa.Column("observed_at", sa.DateTime(timezone=True)),
)

budget_accounts = sa.Table(
    "budget_accounts",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("period", sa.String),
    sa.Column("limit_usd", Money),
    sa.Column("currency", sa.String),
    sa.Column("limit_mode", sa.String),
)

budget_periods = sa.Table(
    "budget_periods",
    metadata,
    sa.Column("budget_id", sa.Uuid, primary_key=True),
    sa.Column("period_start", sa.Date, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("spent_usd", Money),
    sa.Column("uncertain_usd", Money),
    sa.Column("reserved_usd", Money),
    sa.Column("updated_at", sa.DateTime(timezone=True)),
)

budget_reservations = sa.Table(
    "budget_reservations",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("request_id", sa.Uuid),
    sa.Column("attempt_ordinal", sa.Integer),
    sa.Column("reserved_usd", Money),
    sa.Column("settled_usd", Money),
    sa.Column("state", sa.String),
    sa.Column("allocations", JSONType),
    sa.Column("created_at", sa.DateTime(timezone=True)),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
    sa.Column("settled_at", sa.DateTime(timezone=True)),
)
