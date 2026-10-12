"""The control API's tables (SPEC.md section 12.1).

Only the tables a phase uses. Every tenant-owned row carries ``org_id`` and
``project_id`` so isolation is a query predicate and a foreign key, not a
rewrite. The migrations under ``migrations/versions`` are the source of truth; a
test checks these models and the migrations agree.

The gateway reads some of these tables with its own minimal table definitions
(``services/gateway/app/auth/tables.py`` and ``app/routing/tables.py``).
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

# JSONB on PostgreSQL, plain JSON elsewhere (the unit tests run on SQLite).
JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = (sa.CheckConstraint("status IN ('active', 'suspended')", name="status_valid"),)

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(sa.String(200))
    status: Mapped[str] = mapped_column(sa.String(20), default="active")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        # Named explicitly: the naming convention only uses the first column,
        # so these two would otherwise get the same name.
        sa.UniqueConstraint("org_id", "name", name="uq_projects_org_id_name"),
        # Lets virtual_api_keys reference (org_id, id), so a key can never point
        # at a project of another organization.
        sa.UniqueConstraint("org_id", "id", name="uq_projects_org_id_id"),
        sa.CheckConstraint(
            "environment IN ('development', 'staging', 'production')", name="environment_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("organizations.id"))
    environment: Mapped[str] = mapped_column(sa.String(20))
    name: Mapped[str] = mapped_column(sa.String(200))
    # The project's whitelist of task classes, for `tenax/<task-class>` (SPEC.md 5.4).
    task_classes: Mapped[list[str]] = mapped_column(JSONType)
    # The policy `tenax/auto` routes under, and (for observe mode, SPEC.md 7.10)
    # a policy version that is evaluated alongside without ever serving. These
    # reference tables that reference projects, so they are added after both exist.
    default_policy_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "routing_policies.id",
            use_alter=True,
            name="fk_projects_default_policy_id_routing_policies",
        ),
        nullable=True,
    )
    shadow_policy_version_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "routing_policy_versions.id",
            use_alter=True,
            name="fk_projects_shadow_policy_version_id_routing_policy_versions",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class VirtualApiKey(Base):
    __tablename__ = "virtual_api_keys"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_virtual_api_keys_org_id_project_id_projects",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    name: Mapped[str] = mapped_column(sa.String(200))
    # First characters of the key, for identification in lists. Not secret.
    key_prefix: Mapped[str] = mapped_column(sa.String(16))
    # SHA-256 of the full key (keys are high-entropy random strings). The key
    # itself is shown once at creation and never stored.
    key_hash: Mapped[str] = mapped_column(sa.String(64), unique=True)
    scopes: Mapped[list[str]] = mapped_column(JSONType)
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class RoutingPolicy(Base):
    """A named policy. Its versions are immutable; ``active_version_id`` is the pointer."""

    __tablename__ = "routing_policies"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_routing_policies_org_id_project_id_projects",
        ),
        sa.UniqueConstraint("project_id", "name", name="uq_routing_policies_project_id_name"),
        # Lets versions reference (id, project_id), so a version cannot be filed
        # under a policy of another project.
        sa.UniqueConstraint("id", "project_id", name="uq_routing_policies_id_project_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    name: Mapped[str] = mapped_column(sa.String(63))
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "routing_policy_versions.id",
            use_alter=True,
            name="fk_routing_policies_active_version_id_routing_policy_versions",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class RoutingPolicyVersion(Base):
    """One published, immutable version. Never updated or deleted (a trigger enforces it)."""

    __tablename__ = "routing_policy_versions"
    __table_args__ = (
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
        sa.UniqueConstraint(
            "policy_id", "version", name="uq_routing_policy_versions_policy_id_version"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    policy_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    version: Mapped[int] = mapped_column(sa.Integer)
    # The canonical document (adaptive_router.canonical_json), and its SHA-256.
    document: Mapped[dict[str, Any]] = mapped_column(JSONType)
    document_hash: Mapped[str] = mapped_column(sa.String(64))
    published_by: Mapped[str] = mapped_column(sa.String(200))
    published_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name="fk_audit_events_org_id_organizations"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    actor: Mapped[str] = mapped_column(sa.String(200))
    event: Mapped[str] = mapped_column(sa.String(100))
    subject: Mapped[str] = mapped_column(sa.String(200))
    occurred_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    # Already redacted: identifiers and versions, never content.
    event_metadata: Mapped[dict[str, Any]] = mapped_column("metadata", JSONType)


class EvaluationSet(Base):
    """The current version of a labelled example set (SPEC.md 7.8). Items arrive with Lab."""

    __tablename__ = "evaluation_sets"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_evaluation_sets_org_id_project_id_projects",
        ),
        sa.UniqueConstraint("project_id", "name", name="uq_evaluation_sets_project_id_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    name: Mapped[str] = mapped_column(sa.String(100))
    task_class: Mapped[str] = mapped_column(sa.String(32))
    version: Mapped[int] = mapped_column(sa.Integer)
    scoring_method: Mapped[str] = mapped_column(sa.String(32))
    item_count: Mapped[int] = mapped_column(sa.Integer)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class QualityGateResult(Base):
    """An evaluation run's outcome. Valid only for the versions it ran on (SPEC.md 7.8)."""

    __tablename__ = "quality_gate_results"
    __table_args__ = (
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
        sa.UniqueConstraint(
            "evaluation_set_id",
            "evaluation_set_version",
            "deployment_alias",
            "capability_version",
            name="uq_quality_gate_results_run",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    evaluation_set_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    evaluation_set_version: Mapped[int] = mapped_column(sa.Integer)
    # The catalog alias for now; a deployments table replaces it in Phase 3.
    deployment_alias: Mapped[str] = mapped_column(sa.String(63))
    capability_version: Mapped[int] = mapped_column(sa.Integer)
    sample_count: Mapped[int] = mapped_column(sa.Integer)
    pass_rate: Mapped[Decimal] = mapped_column(sa.Numeric(6, 5))
    evaluated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    # "seed" until Lab produces results (Phase 6).
    source: Mapped[str] = mapped_column(sa.String(20))


class OutputTokenStat(Base):
    """Rolling average of observed output tokens (SPEC.md 7.4)."""

    __tablename__ = "output_token_stats"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_output_token_stats_org_id_project_id_projects",
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    task_class: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    # "" is the project and task class aggregate; otherwise a deployment alias.
    deployment_alias: Mapped[str] = mapped_column(sa.String(63), primary_key=True, default="")
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    sample_count: Mapped[int] = mapped_column(sa.Integer)
    rolling_average: Mapped[Decimal] = mapped_column(sa.Numeric(12, 3))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class RoutingDecision(Base):
    """Why a request went where it did, as computed at decision time (SPEC.md 7.7)."""

    __tablename__ = "routing_decisions"
    __table_args__ = (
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
        sa.UniqueConstraint("request_id", name="uq_routing_decisions_request_id"),
        sa.Index("ix_routing_decisions_project_id_created_at", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    # The gateway's req_... id. A foreign key to inference_requests arrives with that table.
    request_id: Mapped[str] = mapped_column(sa.String(64))
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    policy_version_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    task_class: Mapped[str] = mapped_column(sa.String(32))
    strategy: Mapped[str] = mapped_column(sa.String(40))
    selected_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    reason: Mapped[str] = mapped_column(sa.String(60))
    schema_version: Mapped[int] = mapped_column(sa.Integer)
    candidate_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType)
    margin: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    evaluation_ms: Mapped[Decimal] = mapped_column(sa.Numeric(10, 3))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class ShadowDecision(Base):
    """What a shadow policy would have chosen. No upstream call was made (SPEC.md 7.10)."""

    __tablename__ = "shadow_decisions"
    __table_args__ = (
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
        sa.UniqueConstraint("request_id", name="uq_shadow_decisions_request_id"),
        sa.Index("ix_shadow_decisions_project_id_created_at", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    request_id: Mapped[str] = mapped_column(sa.String(64))
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    shadow_policy_version_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    would_select_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    served_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    candidate_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType)
    # Estimates, not measurements: the shadow route was never executed.
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 8), nullable=True)
    predicted_latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    evaluation_ms: Mapped[Decimal] = mapped_column(sa.Numeric(10, 3))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


# --- identity (Phase 3) ---------------------------------------------------------------------


class User(Base):
    """A person who signs in to the management plane. Not a gateway caller: those are keys."""

    __tablename__ = "users"
    __table_args__ = (sa.CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),)

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    # Stored lower-cased; unique across the platform.
    email: Mapped[str] = mapped_column(sa.String(320), unique=True)
    # An argon2id hash, never the password.
    password_hash: Mapped[str] = mapped_column(sa.String(255))
    display_name: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    status: Mapped[str] = mapped_column(sa.String(20), default="active")
    # Consecutive failed sign-ins, and the time until which sign-in is refused.
    failed_login_count: Mapped[int] = mapped_column(sa.Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class OrganizationMembership(Base):
    """Which role a user holds in an organization. Authorization starts here (SPEC.md 13.1)."""

    __tablename__ = "organization_memberships"
    __table_args__ = (
        sa.UniqueConstraint("org_id", "user_id", name="uq_organization_memberships_org_id_user_id"),
        sa.CheckConstraint(
            "role IN ('owner', 'admin', 'engineer', 'analyst', 'viewer')", name="role_valid"
        ),
        sa.Index("ix_organization_memberships_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("organizations.id"))
    user_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(sa.String(20))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class UserSession(Base):
    """A management-plane sign-in. The cookie holds a random token; only its hash is stored."""

    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("users.id"))
    token_hash: Mapped[str] = mapped_column(sa.String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
