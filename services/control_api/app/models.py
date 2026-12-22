"""The control API's tables (SPEC.md section 12.1).

Only the tables a phase uses. Every tenant-owned row carries ``org_id`` and
``project_id`` so isolation is a query predicate and a foreign key, not a
rewrite. The migrations under ``migrations/versions`` are the source of truth; a
test checks these models and the migrations agree.

The gateway reads some of these tables with its own minimal table definitions
(``services/gateway/app/auth/tables.py`` and ``app/routing/tables.py``).
"""

import uuid
from datetime import date, datetime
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
        sa.CheckConstraint(
            "rate_limit_rpm IS NULL OR rate_limit_rpm > 0", name="rate_limit_rpm_positive"
        ),
        sa.CheckConstraint(
            "rate_limit_tpm IS NULL OR rate_limit_tpm > 0", name="rate_limit_tpm_positive"
        ),
        sa.CheckConstraint(
            "max_concurrent_requests IS NULL OR max_concurrent_requests > 0",
            name="max_concurrent_requests_positive",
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
    # Written by the gateway off the request path, at most about once a minute.
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Optional limits (SPEC.md 13.4), enforced by the gateway with counters in Redis.
    # None means no per-key limit; budgets and deployment ceilings still apply.
    rate_limit_rpm: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    rate_limit_tpm: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Requests in flight at once, an open stream included.
    max_concurrent_requests: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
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


class PolicyCanary(Base):
    """A candidate version serving a share of a policy's requests (ADR 0046).

    The baseline is the policy's active version when it starts. The row holds the
    guardrails, the last check and how it ended; the numbers come from the ledger.
    """

    __tablename__ = "policy_canaries"
    __table_args__ = (
        sa.CheckConstraint("percent BETWEEN 1 AND 50", name="percent_valid"),
        sa.CheckConstraint(
            "status IN ('running', 'promoted', 'rolled_back', 'stopped')", name="status_valid"
        ),
        sa.CheckConstraint(
            "(status = 'running') = (ended_at IS NULL)", name="ended_when_not_running"
        ),
        sa.CheckConstraint("baseline_version_id <> candidate_version_id", name="two_versions"),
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
        # Lets a request reference (project_id, id), so it cannot name another project's.
        sa.UniqueConstraint("project_id", "id", name="uq_policy_canaries_project_id_id"),
        sa.Index(
            "uq_policy_canaries_one_running",
            "policy_id",
            unique=True,
            postgresql_where=sa.text("status = 'running'"),
            sqlite_where=sa.text("status = 'running'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    policy_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    baseline_version_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    candidate_version_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    percent: Mapped[int] = mapped_column(sa.Integer)
    guardrails: Mapped[dict[str, Any]] = mapped_column(JSONType)
    status: Mapped[str] = mapped_column(sa.String(20))
    # A changed percentage starts a new stage: requests before it are not compared with
    # requests after it, whose mix of traffic may differ.
    stage_started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    # When the guardrails were last checked. The gateway serves the candidate only while
    # this is recent, so a canary nobody watches is a canary nobody gets.
    checked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The last comparison of the arms (app.canaries.Comparison).
    evaluation: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    started_by: Mapped[str] = mapped_column(sa.String(200))
    ended_by: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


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
    """The current version of a labelled example set (SPEC.md 7.8).

    Its examples are ``EvaluationItem`` rows, sealed for the Lab worker (ADR 0031). A
    new version replaces them; the old version's items are deleted.
    """

    __tablename__ = "evaluation_sets"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_evaluation_sets_org_id_project_id_projects",
        ),
        sa.UniqueConstraint("project_id", "name", name="uq_evaluation_sets_project_id_name"),
        sa.UniqueConstraint(
            "org_id", "project_id", "id", name="uq_evaluation_sets_org_id_project_id_id"
        ),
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
    # Phase 6 (Lab). A result passes when its pass rate reaches the bar on at least
    # min_samples items; policies' gates set their own bar, this one is the set's.
    pass_bar: Mapped[Decimal | None] = mapped_column(sa.Numeric(6, 5), nullable=True)
    min_samples: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Examples written to test Tenax, not taken from anyone's traffic.
    synthetic: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    # The system message sent with every item, sealed like the items.
    instructions_sealed: Mapped[bytes | None] = mapped_column(sa.LargeBinary, nullable=True)
    # SHA-256 of the canonical items and instructions of the current version.
    content_digest: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    max_output_tokens: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    items_purged_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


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
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_quality_gate_results_org_id_deployment_id_deployments",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["evaluation_runs.id"],
            name="fk_quality_gate_results_run_id_evaluation_runs",
        ),
        sa.UniqueConstraint(
            "evaluation_set_id",
            "evaluation_set_version",
            "deployment_id",
            "capability_version",
            name="uq_quality_gate_results_run",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    evaluation_set_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    evaluation_set_version: Mapped[int] = mapped_column(sa.Integer)
    # Valid for this deployment at this capability version only (SPEC.md 7.8), so a
    # result follows the deployment, not whichever alias happens to point at it.
    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    capability_version: Mapped[int] = mapped_column(sa.Integer)
    sample_count: Mapped[int] = mapped_column(sa.Integer)
    pass_rate: Mapped[Decimal] = mapped_column(sa.Numeric(6, 5))
    evaluated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    # "seed" (synthetic development fixtures) or "lab" (an evaluation run, run_id).
    source: Mapped[str] = mapped_column(sa.String(20))
    run_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    # Against the set's pass bar and minimum samples, when the set has them.
    passed: Mapped[bool | None] = mapped_column(sa.Boolean, nullable=True)
    # Items that could not be scored (the call failed). They count as failures.
    error_count: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)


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
    # The nil UUID is the project and task class aggregate; otherwise a deployment.
    # No foreign key: this is derived, rebuildable data, and a primary key cannot
    # be NULL.
    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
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
    # The gateway's req_... id, as in inference_requests.request_id. Not a foreign key:
    # decisions recorded before that table existed have no request row.
    request_id: Mapped[str] = mapped_column(sa.String(64))
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    policy_version_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    task_class: Mapped[str] = mapped_column(sa.String(32))
    strategy: Mapped[str] = mapped_column(sa.String(40))
    selected_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    # The deployment the alias resolved to at decision time. Not a foreign key: a
    # decision is a record of what happened and outlives the deployment.
    selected_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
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
    would_select_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    served_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    served_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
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


class AuthThrottle(Base):
    """Sign-in and sign-up attempts from one client address in the current window.

    The address is stored only as a SHA-256; rows expire with their window
    (``app.retention``). Not tenant data: an attempt comes before anyone is known.
    """

    __tablename__ = "auth_throttles"
    __table_args__ = (sa.Index("ix_auth_throttles_window_start", "window_start"),)

    scope: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    key_hash: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(sa.Integer)


# --- Connect: providers, deployments and the project catalog (Phase 3) -----------------------

# The aggregate row of output_token_stats uses this deployment id.
AGGREGATE_DEPLOYMENT_ID = uuid.UUID(int=0)


class ProviderAccount(Base):
    """An organization's account with an upstream: where to call it and how to authenticate.

    The credential is stored sealed to the gateway's public key (SPEC.md 13.2):
    this API can write it and cannot read it back. ``secret_last4`` is all of it
    that is ever shown.
    """

    __tablename__ = "provider_accounts"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name="fk_provider_accounts_org_id_organizations"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_provider_accounts_created_by_users"
        ),
        sa.UniqueConstraint("org_id", "name", name="uq_provider_accounts_org_id_name"),
        # Lets deployments reference (org_id, id), so a deployment can never use
        # another organization's account.
        sa.UniqueConstraint("org_id", "id", name="uq_provider_accounts_org_id_id"),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'failed', 'disabled')", name="status_valid"
        ),
        sa.CheckConstraint(
            "provider_type IN ('openai_compatible', 'anthropic')", name="provider_type_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    name: Mapped[str] = mapped_column(sa.String(100))
    # The adapter kind (how to speak to it).
    provider_type: Mapped[str] = mapped_column(sa.String(40))
    # The vendor label policies refer to in provider_allowlist ("openai", "ollama"...).
    vendor: Mapped[str] = mapped_column(sa.String(32))
    base_url: Mapped[str] = mapped_column(sa.String(500))
    secret_sealed: Mapped[bytes | None] = mapped_column(sa.LargeBinary, nullable=True)
    secret_key_id: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    secret_last4: Mapped[str | None] = mapped_column(sa.String(4), nullable=True)
    # pending: not yet verified; active: verified, routable; failed: the last
    # verification failed; disabled: switched off by an administrator.
    status: Mapped[str] = mapped_column(sa.String(20), default="pending")
    last_verified_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    # A safe code (UPSTREAM_UNREACHABLE, ...), never a provider response.
    last_error: Mapped[str | None] = mapped_column(sa.String(60), nullable=True)
    credential_rotated_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class Deployment(Base):
    """A callable upstream model: an account, a model identity, and what is known of it."""

    __tablename__ = "deployments"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "provider_account_id"],
            ["provider_accounts.org_id", "provider_accounts.id"],
            name="fk_deployments_org_id_provider_account_id_provider_accounts",
        ),
        sa.UniqueConstraint("org_id", "name", name="uq_deployments_org_id_name"),
        sa.UniqueConstraint("org_id", "id", name="uq_deployments_org_id_id"),
        sa.CheckConstraint(
            "max_concurrency IS NULL OR max_concurrency > 0", name="max_concurrency_positive"
        ),
        sa.CheckConstraint(
            "rate_limit_rpm IS NULL OR rate_limit_rpm > 0", name="rate_limit_rpm_positive"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    provider_account_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    name: Mapped[str] = mapped_column(sa.String(63))
    # The provider's own model identifier, sent upstream.
    model_id: Mapped[str] = mapped_column(sa.String(200))
    region: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    # A strict region rule needs a region that is verified, not just declared.
    region_verified: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(sa.Boolean, default=True)
    # The current capability profile. Quality results are valid for one value of it.
    capability_version: Mapped[int] = mapped_column(sa.Integer, default=1)
    connect_timeout_seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    first_byte_timeout_seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    stream_idle_timeout_seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    request_deadline_seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    # Declared priors the router may assume (SPEC.md 7.5): not measurements.
    latency_prior: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    reliability_prior: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    # Calls in flight at once. None means the gateway's default ceiling, never
    # unlimited (SPEC.md 6.1: unknown is not unlimited).
    max_concurrency: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The provider's own request rate cap for this deployment, if known.
    rate_limit_rpm: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class CapabilityProfile(Base):
    """One version of what a deployment is verified to support. Never edited, only superseded."""

    __tablename__ = "capability_profiles"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_capability_profiles_org_id_deployment_id_deployments",
        ),
    )

    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    version: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    # chat, streaming, stream_usage, system_messages, developer_role. Undeclared is False.
    capabilities: Mapped[dict[str, bool]] = mapped_column(JSONType)
    context_window: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    max_output_tokens: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # "admin_declared", "integration_test"...
    source: Mapped[str] = mapped_column(sa.String(40))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class RateCard(Base):
    """Prices per million tokens, from a date (SPEC.md 7.4). Newer rows supersede older."""

    __tablename__ = "rate_cards"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_rate_cards_org_id_deployment_id_deployments",
        ),
        sa.Index("ix_rate_cards_deployment_id_valid_from", "deployment_id", "valid_from"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    currency: Mapped[str] = mapped_column(sa.String(3))
    input_per_million: Mapped[Decimal] = mapped_column(sa.Numeric(18, 6))
    output_per_million: Mapped[Decimal] = mapped_column(sa.Numeric(18, 6))
    # "provider_list_price" or "admin_declared": shown wherever the price is.
    source: Mapped[str] = mapped_column(sa.String(40))
    verified: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    valid_from: Mapped[date] = mapped_column(sa.Date)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class ModelAlias(Base):
    """A project's stable, client-facing name for one or more deployments (SPEC.md 3.1)."""

    __tablename__ = "model_aliases"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name="fk_model_aliases_org_id_project_id_projects",
        ),
        sa.UniqueConstraint("project_id", "alias", name="uq_model_aliases_project_id_alias"),
        sa.UniqueConstraint(
            "org_id", "project_id", "id", name="uq_model_aliases_org_id_project_id_id"
        ),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    alias: Mapped[str] = mapped_column(sa.String(63))
    status: Mapped[str] = mapped_column(sa.String(20), default="active")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class AliasDeployment(Base):
    """Which deployments an alias may use, in priority order (lowest number first)."""

    __tablename__ = "alias_deployments"
    __table_args__ = (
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
        sa.CheckConstraint(
            "approval_status IN ('approved', 'pending', 'revoked')", name="approval_status_valid"
        ),
    )

    alias_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    priority: Mapped[int] = mapped_column(sa.Integer, default=0)
    approval_status: Mapped[str] = mapped_column(sa.String(20), default="approved")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class DeploymentHealth(Base):
    """One health probe of a deployment (SPEC.md 6.1). A sample, not a live status."""

    __tablename__ = "deployment_health"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name="fk_deployment_health_org_id_deployment_id_deployments",
        ),
        sa.CheckConstraint("status IN ('ok', 'failed')", name="status_valid"),
        sa.Index("ix_deployment_health_deployment_id_checked_at", "deployment_id", "checked_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    checked_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    status: Mapped[str] = mapped_column(sa.String(20))
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # A safe code, never a provider response body.
    error_code: Mapped[str | None] = mapped_column(sa.String(60), nullable=True)


# --- Phase 4: requests, attempts, usage, cost and budgets (SPEC.md 12.1, 14) ---------------

Money = sa.Numeric(18, 8)


def _project_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["org_id", "project_id"],
        ["projects.org_id", "projects.id"],
        name=f"fk_{table}_org_id_project_id_projects",
    )


class LiveShadowConfig(Base):
    """Permission to call a shadow policy's choice for a sample of requests (ADR 0047).

    For exactly one shadow version, up to a daily spend, until a date. ``id`` changes
    with every approval, so samples of two approvals are drawn independently.
    """

    __tablename__ = "live_shadow_configs"
    __table_args__ = (
        _project_fk("live_shadow_configs"),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_live_shadow_configs_policy_version_id_policy_versions",
        ),
        sa.CheckConstraint("sample_percent BETWEEN 1 AND 50", name="sample_valid"),
        sa.CheckConstraint("daily_limit_usd > 0", name="limit_valid"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    policy_version_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    sample_percent: Mapped[int] = mapped_column(sa.Integer)
    daily_limit_usd: Mapped[Decimal] = mapped_column(Money)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    approved_by: Mapped[str] = mapped_column(sa.String(200))
    approved_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class LiveShadowDay(Base):
    """What a project's live shadow calls cost on one UTC day. Written by the gateway."""

    __tablename__ = "live_shadow_days"
    __table_args__ = (_project_fk("live_shadow_days"),)

    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    day: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    # Settled cost, plus the upper bound of calls in progress (or lost in a crash).
    spent_usd: Mapped[Decimal] = mapped_column(Money)
    calls: Mapped[int] = mapped_column(sa.Integer)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class LiveShadowResult(Base):
    """One sampled request whose two routes differ: how both fared, never what they said."""

    __tablename__ = "live_shadow_results"
    __table_args__ = (
        _project_fk("live_shadow_results"),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_live_shadow_results_policy_version_id_policy_versions",
        ),
        sa.CheckConstraint("outcome IN ('succeeded', 'failed', 'skipped')", name="outcome_valid"),
        sa.Index("ix_live_shadow_results_project_id_created_at", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    config_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    policy_version_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    # The served request, and the shadow call's own ledger row (null when none was opened).
    # Neither is a foreign key: retention deletes requests in batches of their own.
    request_id: Mapped[str] = mapped_column(sa.String(64))
    shadow_request_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    task_class: Mapped[str] = mapped_column(sa.String(32))
    streamed: Mapped[bool] = mapped_column(sa.Boolean)
    outcome: Mapped[str] = mapped_column(sa.String(20))
    # Why it was skipped, or the error code of a failed call.
    reason: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    served_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    served_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    served_succeeded: Mapped[bool] = mapped_column(sa.Boolean)
    # From dispatch to the response, or to a stream's first chunk, on both sides.
    served_latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    served_cost_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    # Uncertain: an upper bound, because usage was not reported.
    served_cost_uncertain: Mapped[bool] = mapped_column(sa.Boolean)
    shadow_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    shadow_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    shadow_latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    shadow_cost_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    shadow_cost_uncertain: Mapped[bool] = mapped_column(sa.Boolean)
    # Whether the two answers were the same text. Null when they were not compared.
    # Agreement is not quality: both may be wrong, and different answers may both be right.
    answers_match: Mapped[bool | None] = mapped_column(sa.Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class InferenceRequest(Base):
    """One governed request, written by the gateway before its first upstream call.

    Metadata only (SPEC.md 13.3): never the prompt or the response.
    """

    __tablename__ = "inference_requests"
    __table_args__ = (
        _project_fk("inference_requests"),
        sa.ForeignKeyConstraint(
            ["policy_version_id"],
            ["routing_policy_versions.id"],
            name="fk_inference_requests_policy_version_id_routing_policy_versions",
        ),
        sa.UniqueConstraint("request_id", name="uq_inference_requests_request_id"),
        sa.UniqueConstraint("project_id", "id", name="uq_inference_requests_project_id_id"),
        sa.CheckConstraint(
            "status IN ('in_progress', 'succeeded', 'failed', 'rejected', 'interrupted', "
            "'cancelled')",
            name="status_valid",
        ),
        sa.CheckConstraint("origin IN ('api', 'lab', 'shadow')", name="origin_valid"),
        sa.CheckConstraint("canary_arm IN ('baseline', 'candidate')", name="canary_arm_valid"),
        sa.CheckConstraint("(canary_id IS NULL) = (canary_arm IS NULL)", name="canary_whole"),
        sa.ForeignKeyConstraint(
            ["project_id", "canary_id"],
            ["policy_canaries.project_id", "policy_canaries.id"],
            name="fk_inference_requests_project_id_canary_id_policy_canaries",
        ),
        # The guardrail check's query (revision 0011).
        sa.Index(
            "ix_inference_requests_canary_id_started_at",
            "canary_id",
            "started_at",
            postgresql_where=sa.text("canary_id IS NOT NULL"),
            sqlite_where=sa.text("canary_id IS NOT NULL"),
        ),
        sa.Index("ix_inference_requests_project_id_started_at", "project_id", "started_at"),
        # Organization-wide Insights (revision 0008).
        sa.Index("ix_inference_requests_org_id_started_at", "org_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    # The gateway's req_... id, which the client sees.
    request_id: Mapped[str] = mapped_column(sa.String(64))
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    # Not a foreign key: the record outlives the key.
    key_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    policy_version_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    requested_model: Mapped[str] = mapped_column(sa.String(100))
    task_class: Mapped[str] = mapped_column(sa.String(32))
    streamed: Mapped[bool] = mapped_column(sa.Boolean)
    # "api": an application's request; "lab": a call Tenax Lab made; "shadow": an approved
    # live shadow call (ADR 0047). Only the first has a key and a routing decision.
    origin: Mapped[str] = mapped_column(sa.String(10), server_default="api")
    # The canary this request was part of, and the arm that served it (ADR 0046).
    canary_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    canary_arm: Mapped[str | None] = mapped_column(sa.String(10), nullable=True)
    status: Mapped[str] = mapped_column(sa.String(20))
    error_code: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    # Upstream calls made (skipped targets are attempts rows but not counted here).
    attempt_count: Mapped[int] = mapped_column(sa.Integer)
    served_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    served_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    # The sum of the attempts' cost observations; uncertain when any is an upper bound.
    cost_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    cost_uncertain: Mapped[bool] = mapped_column(sa.Boolean)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class UpstreamAttempt(Base):
    """One step of a request's attempt chain (SPEC.md 8.2): a call, or a target skipped."""

    __tablename__ = "upstream_attempts"
    __table_args__ = (
        _project_fk("upstream_attempts"),
        sa.ForeignKeyConstraint(
            ["project_id", "request_id"],
            ["inference_requests.project_id", "inference_requests.id"],
            name="fk_upstream_attempts_project_id_request_id_inference_requests",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "request_id", "ordinal", name="uq_upstream_attempts_request_id_ordinal"
        ),
        sa.UniqueConstraint("project_id", "id", name="uq_upstream_attempts_project_id_id"),
        sa.CheckConstraint("kind IN ('initial', 'retry', 'fallback')", name="kind_valid"),
        sa.CheckConstraint(
            "outcome IN ('succeeded', 'failed', 'interrupted', 'cancelled', 'skipped')",
            name="outcome_valid",
        ),
        sa.CheckConstraint(
            "usage_status IN ('reported', 'uncertain', 'none')", name="usage_status_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    request_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    ordinal: Mapped[int] = mapped_column(sa.Integer)
    # initial: the routed choice; retry: the same deployment again; fallback:
    # another eligible alias from the decision's ranking.
    kind: Mapped[str] = mapped_column(sa.String(10))
    outcome: Mapped[str] = mapped_column(sa.String(16))
    alias: Mapped[str] = mapped_column(sa.String(63))
    # Not a foreign key: the record outlives the deployment.
    deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    provider: Mapped[str] = mapped_column(sa.String(32))
    response_status: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # A fixed vocabulary (timeout, unavailable, CIRCUIT_OPEN, ...), never upstream text.
    error_type: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    # reported: the provider said; uncertain: tokens may have been used but were not
    # reported; none: no tokens can have been used.
    usage_status: Mapped[str] = mapped_column(sa.String(12))
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    first_byte_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class UsageObservation(Base):
    """Tokens one attempt used: as reported, or an upper bound when not reported."""

    __tablename__ = "usage_observations"
    __table_args__ = (
        _project_fk("usage_observations"),
        sa.ForeignKeyConstraint(
            ["project_id", "attempt_id"],
            ["upstream_attempts.project_id", "upstream_attempts.id"],
            name="fk_usage_observations_project_id_attempt_id_upstream_attempts",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("attempt_id", name="uq_usage_observations_attempt_id"),
        sa.CheckConstraint(
            "source IN ('provider_reported', 'gateway_upper_bound')", name="source_valid"
        ),
        sa.CheckConstraint("confidence IN ('reported', 'upper_bound')", name="confidence_valid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    attempt_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    input_tokens: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    source: Mapped[str] = mapped_column(sa.String(32))
    confidence: Mapped[str] = mapped_column(sa.String(12))
    observed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class CostObservation(Base):
    """What one attempt cost (SPEC.md 14.1): calculated, or a conservative upper bound."""

    __tablename__ = "cost_observations"
    __table_args__ = (
        _project_fk("cost_observations"),
        sa.ForeignKeyConstraint(
            ["project_id", "attempt_id"],
            ["upstream_attempts.project_id", "upstream_attempts.id"],
            name="fk_cost_observations_project_id_attempt_id_upstream_attempts",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("attempt_id", name="uq_cost_observations_attempt_id"),
        sa.CheckConstraint("currency = 'USD'", name="currency_usd"),
        sa.CheckConstraint(
            "source IN ('calculated_from_reported_usage', 'reservation_upper_bound')",
            name="source_valid",
        ),
        sa.CheckConstraint("amount_usd >= 0", name="amount_usd_valid"),
        sa.Index("ix_cost_observations_project_id_observed_at", "project_id", "observed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    attempt_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    # The rate card version the amount was calculated with.
    rate_card_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    amount_usd: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(sa.String(3))
    source: Mapped[str] = mapped_column(sa.String(40))
    uncertain: Mapped[bool] = mapped_column(sa.Boolean)
    observed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class BudgetAccount(Base):
    """A project's daily or monthly spend limit, in USD, reset at 00:00 UTC (SPEC.md 14.2)."""

    __tablename__ = "budget_accounts"
    __table_args__ = (
        _project_fk("budget_accounts"),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_budget_accounts_created_by_users"
        ),
        sa.UniqueConstraint("project_id", "period", name="uq_budget_accounts_project_id_period"),
        sa.UniqueConstraint("project_id", "id", name="uq_budget_accounts_project_id_id"),
        sa.CheckConstraint("period IN ('daily', 'monthly')", name="period_valid"),
        sa.CheckConstraint("limit_mode IN ('hard', 'soft')", name="limit_mode_valid"),
        sa.CheckConstraint("currency = 'USD'", name="currency_usd"),
        sa.CheckConstraint("limit_usd > 0", name="limit_usd_positive"),
        sa.CheckConstraint(
            "alert_threshold_percent BETWEEN 1 AND 100", name="alert_threshold_percent_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    period: Mapped[str] = mapped_column(sa.String(10))
    limit_usd: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(sa.String(3), default="USD")
    # hard: a request that cannot reserve its upper bound is refused before any
    # upstream call; soft: never refuses, only reports.
    limit_mode: Mapped[str] = mapped_column(sa.String(10))
    alert_threshold_percent: Mapped[int] = mapped_column(sa.Integer, default=80)
    created_by: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class BudgetPeriod(Base):
    """A budget's counters for one period: the row admission updates atomically."""

    __tablename__ = "budget_periods"
    __table_args__ = (
        _project_fk("budget_periods"),
        sa.ForeignKeyConstraint(
            ["project_id", "budget_id"],
            ["budget_accounts.project_id", "budget_accounts.id"],
            name="fk_budget_periods_project_id_budget_id_budget_accounts",
            ondelete="CASCADE",
        ),
    )

    budget_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    # 00:00 UTC of the day, or of the first day of the month.
    period_start: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    # Settled cost, including upper bounds charged when usage was not reported...
    spent_usd: Mapped[Decimal] = mapped_column(Money)
    # ...of which this much is such an upper bound rather than a calculation.
    uncertain_usd: Mapped[Decimal] = mapped_column(Money)
    # Held by attempts still in flight.
    reserved_usd: Mapped[Decimal] = mapped_column(Money)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class BudgetReservation(Base):
    """One attempt's hold on its project's budgets, until it is settled or expires."""

    __tablename__ = "budget_reservations"
    __table_args__ = (
        _project_fk("budget_reservations"),
        sa.ForeignKeyConstraint(
            ["project_id", "request_id"],
            ["inference_requests.project_id", "inference_requests.id"],
            name="fk_budget_reservations_project_id_request_id_inference_requests",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("state IN ('reserved', 'settled', 'expired')", name="state_valid"),
        sa.CheckConstraint("reserved_usd >= 0", name="reserved_usd_valid"),
        sa.Index("ix_budget_reservations_state_expires_at", "state", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    request_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    attempt_ordinal: Mapped[int] = mapped_column(sa.Integer)
    reserved_usd: Mapped[Decimal] = mapped_column(Money)
    settled_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    state: Mapped[str] = mapped_column(sa.String(10))
    # The budget period rows this hold was added to: [{"budget_id", "period_start"}].
    allocations: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


# --- Phase 6: Tenax Lab (ADRs 0030, 0031) ----------------------------------------------------


def _set_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["org_id", "project_id", "evaluation_set_id"],
        ["evaluation_sets.org_id", "evaluation_sets.project_id", "evaluation_sets.id"],
        name=f"fk_{table}_evaluation_set_id_evaluation_sets",
    )


class EvaluationItem(Base):
    """One example of an evaluation set version, sealed: only the Lab worker can open it."""

    __tablename__ = "evaluation_items"
    __table_args__ = (
        _project_fk("evaluation_items"),
        _set_fk("evaluation_items"),
        sa.UniqueConstraint(
            "evaluation_set_id",
            "set_version",
            "ordinal",
            name="uq_evaluation_items_evaluation_set_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    evaluation_set_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    set_version: Mapped[int] = mapped_column(sa.Integer)
    ordinal: Mapped[int] = mapped_column(sa.Integer)
    sealed: Mapped[bytes] = mapped_column(sa.LargeBinary)
    input_chars: Mapped[int] = mapped_column(sa.Integer)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class EvaluationRun(Base):
    """Scoring deployments on one evaluation set version, by calling them (billable)."""

    __tablename__ = "evaluation_runs"
    __table_args__ = (
        _project_fk("evaluation_runs"),
        _set_fk("evaluation_runs"),
        sa.ForeignKeyConstraint(
            ["requested_by"], ["users.id"], name="fk_evaluation_runs_requested_by_users"
        ),
        sa.UniqueConstraint("org_id", "project_id", "id", name="uq_evaluation_runs_org_id"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')", name="status_valid"
        ),
        sa.Index("ix_evaluation_runs_status_created_at", "status", "created_at"),
        sa.Index(
            "ix_evaluation_runs_evaluation_set_id_created_at", "evaluation_set_id", "created_at"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    evaluation_set_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    set_version: Mapped[int] = mapped_column(sa.Integer)
    status: Mapped[str] = mapped_column(sa.String(16))
    targets: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    max_spend_usd: Mapped[Decimal] = mapped_column(Money)
    spent_usd: Mapped[Decimal] = mapped_column(Money, server_default="0")
    spent_uncertain: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    summary: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONType, nullable=True)
    error_code: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class EvaluationRunItem(Base):
    """How one item fared on one deployment. Never the prompt or the answer."""

    __tablename__ = "evaluation_run_items"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "run_id"],
            ["evaluation_runs.org_id", "evaluation_runs.project_id", "evaluation_runs.id"],
            name="fk_evaluation_run_items_run_id_evaluation_runs",
        ),
        sa.CheckConstraint("outcome IN ('pass', 'fail', 'error')", name="outcome_valid"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    deployment_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    outcome: Mapped[str] = mapped_column(sa.String(8))
    error_code: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    # The req_... id of the ledger row: its trace in Insights.
    request_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)


class BenchmarkRun(Base):
    """Policies compared over one workload, from one stored snapshot (SPEC.md 15)."""

    __tablename__ = "benchmark_runs"
    __table_args__ = (
        _project_fk("benchmark_runs"),
        sa.ForeignKeyConstraint(
            ["requested_by"], ["users.id"], name="fk_benchmark_runs_requested_by_users"
        ),
        sa.ForeignKeyConstraint(
            ["rerun_of"], ["benchmark_runs.id"], name="fk_benchmark_runs_rerun_of_benchmark_runs"
        ),
        sa.UniqueConstraint("org_id", "project_id", "id", name="uq_benchmark_runs_org_id"),
        sa.CheckConstraint("kind IN ('simulated', 'replayed', 'live')", name="kind_valid"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')", name="status_valid"
        ),
        sa.Index("ix_benchmark_runs_status_created_at", "status", "created_at"),
        sa.Index("ix_benchmark_runs_project_id_created_at", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    kind: Mapped[str] = mapped_column(sa.String(10))
    status: Mapped[str] = mapped_column(sa.String(16))
    name: Mapped[str] = mapped_column(sa.String(100))
    workload_name: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    workload_version: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    workload_digest: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    window_start: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    window_end: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    seed: Mapped[int] = mapped_column(sa.BigInteger)
    repetitions: Mapped[int] = mapped_column(sa.Integer)
    policies: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType)
    snapshot_digest: Mapped[str] = mapped_column(sa.String(64))
    cases: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONType, nullable=True)
    max_spend_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    spent_usd: Mapped[Decimal] = mapped_column(Money, server_default="0")
    spent_uncertain: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    results_digest: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    decisions_digest: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    rerun_of: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    error_code: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class BenchmarkResult(Base):
    """One sample under one policy: metrics, how they are known, and a trace link."""

    __tablename__ = "benchmark_results"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["org_id", "project_id", "run_id"],
            ["benchmark_runs.org_id", "benchmark_runs.project_id", "benchmark_runs.id"],
            name="fk_benchmark_results_run_id_benchmark_runs",
        ),
        sa.CheckConstraint(
            "outcome IN ('succeeded', 'failed', 'rejected', 'unknown')", name="outcome_valid"
        ),
        sa.CheckConstraint(
            "measurement IN ('simulated', 'estimated', 'measured')", name="measurement_valid"
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True)
    policy_key: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    sample: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid)
    case_id: Mapped[str] = mapped_column(sa.String(100))
    repetition: Mapped[int] = mapped_column(sa.Integer)
    task_class: Mapped[str] = mapped_column(sa.String(32))
    selected_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    selection_reason: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(sa.String(10))
    error_code: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    served_alias: Mapped[str | None] = mapped_column(sa.String(63), nullable=True)
    served_deployment_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid, nullable=True)
    attempts: Mapped[int] = mapped_column(sa.Integer)
    fallback: Mapped[bool] = mapped_column(sa.Boolean)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    ttfb_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    cost_uncertain: Mapped[bool] = mapped_column(sa.Boolean)
    quality_pass: Mapped[bool | None] = mapped_column(sa.Boolean, nullable=True)
    measurement: Mapped[str] = mapped_column(sa.String(10))
    # The req_... id of the ledger row: its trace in Insights.
    request_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
