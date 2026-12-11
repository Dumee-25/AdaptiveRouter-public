"""The slice of the control API's schema that the gateway reads.

The Alembic migrations in ``services/control_api`` are the source of truth;
these definitions cover only the columns key lookup needs. The Compose smoke
test runs the lookup against the real migrated PostgreSQL schema, which is what
catches this drifting.
"""

import sqlalchemy as sa

metadata = sa.MetaData()

organizations = sa.Table(
    "organizations",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("status", sa.String),
)

projects = sa.Table(
    "projects",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("environment", sa.String),
    sa.Column("task_classes", sa.JSON),
    # The policy tenax/auto routes under, and the version observe mode evaluates
    # alongside it (SPEC.md sections 7.10 and 12.1). Read by app/routing.
    sa.Column("default_policy_id", sa.Uuid),
    sa.Column("shadow_policy_version_id", sa.Uuid),
)

virtual_api_keys = sa.Table(
    "virtual_api_keys",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("org_id", sa.Uuid),
    sa.Column("project_id", sa.Uuid),
    sa.Column("key_prefix", sa.String),
    sa.Column("key_hash", sa.String),
    sa.Column("scopes", sa.JSON),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    # Written off the request path, at most about once a minute per key.
    sa.Column("last_used_at", sa.DateTime(timezone=True)),
    # Phase 4: optional limits, enforced with counters in Redis.
    sa.Column("rate_limit_rpm", sa.Integer),
    sa.Column("rate_limit_tpm", sa.Integer),
    sa.Column("max_concurrent_requests", sa.Integer),
)
