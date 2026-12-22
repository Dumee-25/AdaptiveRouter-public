"""Approving live shadow calls (SPEC.md 7.10, ADR 0048).

Observe mode costs nothing and sends nothing. Live shadow makes an extra, billed call to
another model with a copy of an application's request, so somebody who may spend and may
publish policies has to approve it, saying they accept both. An approval names exactly one
shadow version, a share of requests, a daily spend limit and an end at most
``MAX_DAYS`` away. There is one per project; approving again replaces it.

It ends when it expires, when somebody ends it, and when the project's shadow policy moves
(``policies.set_shadow_version``): approving one version says nothing about another.

The gateway reads the approval with each request and enforces it; nothing here calls a model.
"""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app import audit
from app.connect import money
from app.models import LiveShadowConfig, LiveShadowDay, Project
from app.policies import LIVE_SHADOW_ENDED, find_live_shadow

MAX_SAMPLE_PERCENT = 50
MAX_DAYS = 30
MAX_DAILY_LIMIT_USD = Decimal(1000)


class NoShadowPolicy(Exception):
    """The project has no shadow version to approve calls for."""


def approve(
    db: Session,
    *,
    project: Project,
    sample_percent: int,
    daily_limit_usd: Decimal,
    days: int,
    actor: str,
    now: datetime,
) -> LiveShadowConfig:
    """Approve (or replace the approval of) the project's current shadow version."""
    # Moving the shadow pointer updates this row, so the two happen one after the other
    # and an approval of the previous version cannot be left behind.
    db.refresh(project, with_for_update=True)
    version_id = project.shadow_policy_version_id
    if version_id is None:
        raise NoShadowPolicy
    config = find_live_shadow(db, project)
    if config is None:
        config = LiveShadowConfig(project_id=project.id, org_id=project.org_id)
        db.add(config)
    # A new id draws a new sample, and tells results of two approvals apart.
    config.id = uuid.uuid4()
    config.policy_version_id = version_id
    config.sample_percent = sample_percent
    config.daily_limit_usd = daily_limit_usd
    config.expires_at = now + timedelta(days=days)
    config.approved_by = actor
    config.approved_at = now
    db.flush()
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=actor,
        event="live_shadow.approved",
        subject=f"project:{project.id}",
        metadata={
            "config_id": str(config.id),
            "policy_version_id": str(version_id),
            "sample_percent": sample_percent,
            "daily_limit_usd": money(daily_limit_usd),
            "expires_at": config.expires_at.isoformat(),
        },
    )
    return config


def end(db: Session, *, project: Project, actor: str) -> None:
    """End the approval, if there is one. The gateway stops at the next request it reads."""
    config = find_live_shadow(db, project)
    if config is None:
        return
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=actor,
        event=LIVE_SHADOW_ENDED,
        subject=f"project:{project.id}",
        metadata={"config_id": str(config.id), "reason": "ENDED"},
    )
    db.delete(config)
    db.flush()


def today(db: Session, project: Project, now: datetime) -> LiveShadowDay | None:
    """What this UTC day's calls have cost so far, as the gateway counts it."""
    return db.scalar(
        sa.select(LiveShadowDay).where(
            LiveShadowDay.project_id == project.id, LiveShadowDay.day == now.date()
        )
    )
