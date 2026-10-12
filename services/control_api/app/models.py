"""Tenancy and virtual API key tables (SPEC.md section 12.1).

Only the tables Phase 1 uses. Every tenant-owned row carries ``org_id`` and
``project_id`` so later phases add isolation without a schema rewrite. The
migration (``migrations/versions/0002_tenancy_and_keys.py``) is the source of
truth; a test checks these models and the migrations agree.

The gateway reads ``virtual_api_keys`` and ``projects`` with its own minimal
table definitions (``services/gateway/app/auth/tables.py``).
"""

import uuid
from datetime import datetime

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
