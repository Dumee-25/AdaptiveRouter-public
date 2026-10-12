"""Audit events (SPEC.md sections 10.8 and 13.2).

Credential changes, key issue and revocation, policy changes, access grants and
sign-in security events are recorded with who did it and to what. The metadata
holds identifiers and versions, never content or secrets.

Events are added to the caller's transaction: if the change rolls back, so does
the record, and a change can never be committed without its record.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import AuditEvent


def actor_for_user(user_id: UUID) -> str:
    return f"user:{user_id}"


def record(
    session: Session,
    *,
    org_id: UUID,
    actor: str,
    event: str,
    subject: str,
    project_id: UUID | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    session.add(
        AuditEvent(
            org_id=org_id,
            project_id=project_id,
            actor=actor,
            event=event,
            subject=subject,
            event_metadata=dict(metadata or {}),
        )
    )
