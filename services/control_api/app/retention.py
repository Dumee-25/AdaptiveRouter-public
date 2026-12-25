"""Delete what is older than its retention window: ``python -m app.retention``.

SPEC.md 13.3 and 19 (ADR 0039). Tenax keeps no prompt or response by default, so
what ages out is metadata:

- **Request traces** (``RETENTION_TRACE_DAYS``, default 90, at least 35): a request,
  its routing decision, its attempts, their usage and cost, and its budget holds, all
  together, so a trace is never left half there. Requests still in progress are left
  alone. Shadow decisions and live shadow results and daily totals go with the same
  window. Budget *periods* (the running totals budgets are enforced against) are kept,
  so deleting old cost rows never frees spend; the window is at least 35 days so a
  month's period can always be rebuilt from its own rows. Lab results keep their
  numbers, and a link from one to a deleted trace no longer resolves.
- **Sessions** (``RETENTION_SESSION_DAYS``, default 30): ended sessions (signed out,
  revoked or expired), that long after they ended.
- **Sign-in throttling** (``auth_throttles``): rows whose window has passed.
- **Audit events** (``RETENTION_AUDIT_DAYS``): kept for ever unless set, and then at
  least 365 days.

It runs as a dry run unless ``--apply`` is given, and prints how many rows of each
kind it would delete, or did. Deletion is in batches of ``--batch-size`` requests,
one transaction each, so it never holds long locks on the ledger the gateway is
writing to. An applied run records ``retention.applied`` in the audit log of every
organization it deleted traces of, with the counts and the window.

Run it from a scheduler (cron, a Kubernetes CronJob) once a day; see
docs/operations/retention.md.
"""

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import audit
from app.db import create_db_engine
from app.identity import throttle
from app.models import (
    AuditEvent,
    AuthThrottle,
    BudgetReservation,
    CostObservation,
    InferenceRequest,
    LiveShadowDay,
    LiveShadowResult,
    RoutingDecision,
    ShadowDecision,
    UpstreamAttempt,
    UsageObservation,
    UserSession,
)
from app.settings import Settings

ACTOR = "system:retention"


@dataclass
class Report:
    """Rows deleted (or that would be), by table, and requests by organization."""

    rows: Counter[str] = field(default_factory=Counter)
    requests_by_org: Counter[UUID] = field(default_factory=Counter)

    def lines(self, *, applied: bool) -> list[str]:
        verb = "deleted" if applied else "would delete"
        if not self.rows:
            return ["nothing is past its retention window"]
        return [f"{verb} {count} {table}" for table, count in sorted(self.rows.items())]


def _trace_batch(db: Session, cutoff: datetime, batch_size: int) -> list[tuple[UUID, UUID]]:
    """(request id, org id) of the oldest finished requests started before ``cutoff``."""
    rows = db.execute(
        sa.select(InferenceRequest.id, InferenceRequest.org_id)
        .where(InferenceRequest.started_at < cutoff, InferenceRequest.status != "in_progress")
        .order_by(InferenceRequest.started_at)
        .limit(batch_size)
    ).all()
    return [(request_id, org_id) for request_id, org_id in rows]


def _delete_traces(db: Session, request_ids: list[UUID], report: Report) -> None:
    """One batch of requests and everything that hangs off them, children first."""
    attempts = sa.select(UpstreamAttempt.id).where(UpstreamAttempt.request_id.in_(request_ids))
    for table, condition in [
        (CostObservation, CostObservation.attempt_id.in_(attempts)),
        (UsageObservation, UsageObservation.attempt_id.in_(attempts)),
        (UpstreamAttempt, UpstreamAttempt.request_id.in_(request_ids)),
        (BudgetReservation, BudgetReservation.request_id.in_(request_ids)),
        # A routing decision shares its id with its request (ADR 0034).
        (RoutingDecision, RoutingDecision.id.in_(request_ids)),
        (InferenceRequest, InferenceRequest.id.in_(request_ids)),
    ]:
        result = db.execute(
            sa.delete(table).where(condition).execution_options(synchronize_session=False)
        )
        report.rows[table.__tablename__] += int(result.rowcount or 0)  # type: ignore[attr-defined]


def _count_traces(db: Session, cutoff: datetime, report: Report) -> None:
    old = (
        sa.select(InferenceRequest.id)
        .where(InferenceRequest.started_at < cutoff, InferenceRequest.status != "in_progress")
        .scalar_subquery()
    )
    attempts = sa.select(UpstreamAttempt.id).where(UpstreamAttempt.request_id.in_(old))
    for table, condition in [
        (CostObservation, CostObservation.attempt_id.in_(attempts)),
        (UsageObservation, UsageObservation.attempt_id.in_(attempts)),
        (UpstreamAttempt, UpstreamAttempt.request_id.in_(old)),
        (BudgetReservation, BudgetReservation.request_id.in_(old)),
        (RoutingDecision, RoutingDecision.id.in_(old)),
        (InferenceRequest, InferenceRequest.id.in_(old)),
    ]:
        count = db.scalar(sa.select(sa.func.count()).select_from(table).where(condition)) or 0
        if count:
            report.rows[table.__tablename__] += count
    for org_id, count in db.execute(
        sa.select(InferenceRequest.org_id, sa.func.count())
        .where(InferenceRequest.id.in_(old))
        .group_by(InferenceRequest.org_id)
    ).all():
        report.requests_by_org[org_id] += count


def _simple(
    db: Session, report: Report, table: type, condition: sa.ColumnElement[bool], *, apply: bool
) -> None:
    name: str = table.__tablename__  # type: ignore[attr-defined]
    if apply:
        result = db.execute(
            sa.delete(table).where(condition).execution_options(synchronize_session=False)
        )
        count = int(result.rowcount or 0)  # type: ignore[attr-defined]
    else:
        count = db.scalar(sa.select(sa.func.count()).select_from(table).where(condition)) or 0
    if count:
        report.rows[name] += count


def run_retention(
    engine: Engine,
    settings: Settings,
    *,
    now: datetime,
    apply: bool,
    batch_size: int = 1000,
) -> Report:
    report = Report()
    trace_cutoff = now - timedelta(days=settings.retention_trace_days)

    if apply:
        while True:
            with Session(engine) as db, db.begin():
                batch = _trace_batch(db, trace_cutoff, batch_size)
                if not batch:
                    break
                _delete_traces(db, [request_id for request_id, _ in batch], report)
                report.requests_by_org.update(org_id for _, org_id in batch)
    else:
        with Session(engine) as db:
            _count_traces(db, trace_cutoff, report)

    with Session(engine) as db, db.begin():
        _simple(
            db,
            report,
            ShadowDecision,
            ShadowDecision.created_at < trace_cutoff,
            apply=apply,
        )
        _simple(
            db,
            report,
            LiveShadowResult,
            LiveShadowResult.created_at < trace_cutoff,
            apply=apply,
        )
        # Its daily limit was enforced on the day itself; an old day limits nothing.
        _simple(
            db,
            report,
            LiveShadowDay,
            LiveShadowDay.day < trace_cutoff.date(),
            apply=apply,
        )
        # Decisions whose request never got a ledger row (written before Phase 7).
        _simple(
            db,
            report,
            RoutingDecision,
            sa.and_(
                RoutingDecision.created_at < trace_cutoff,
                ~sa.exists().where(InferenceRequest.id == RoutingDecision.id),
            ),
            apply=apply,
        )
        session_cutoff = now - timedelta(days=settings.retention_session_days)
        _simple(
            db,
            report,
            UserSession,
            sa.or_(
                UserSession.revoked_at < session_cutoff,
                sa.and_(UserSession.revoked_at.is_(None), UserSession.expires_at < session_cutoff),
            ),
            apply=apply,
        )
        longest = max(settings.login_ip_window_seconds, settings.signup_ip_window_seconds)
        if apply:
            purged = throttle.purge_expired(db, now=now, longest_window_seconds=longest)
            if purged:
                report.rows["auth_throttles"] += purged
        else:
            _simple(
                db,
                report,
                AuthThrottle,
                AuthThrottle.window_start <= now - timedelta(seconds=longest),
                apply=False,
            )
        if settings.retention_audit_days is not None:
            _simple(
                db,
                report,
                AuditEvent,
                AuditEvent.occurred_at < now - timedelta(days=settings.retention_audit_days),
                apply=apply,
            )
        if apply:
            for org_id, requests in sorted(report.requests_by_org.items()):
                audit.record(
                    db,
                    org_id=org_id,
                    actor=ACTOR,
                    event="retention.applied",
                    subject=f"organization:{org_id}",
                    metadata={
                        "requests_deleted": requests,
                        "trace_days": settings.retention_trace_days,
                        "cutoff": trace_cutoff.isoformat(),
                    },
                )
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.retention",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--apply", action="store_true", help="delete (default: a dry run)")
    parser.add_argument("--batch-size", type=int, default=1000, help="requests per transaction")
    return parser


def run(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    now: datetime | None = None,
) -> int:
    args = _parser().parse_args(argv)
    if args.batch_size < 1:
        print("error: --batch-size must be at least 1", file=sys.stderr)
        return 1
    try:
        settings = settings or Settings()
    except ValidationError as exc:
        names = ", ".join(str(error["loc"][0]).upper() for error in exc.errors() if error["loc"])
        print(f"error: invalid configuration: {names}", file=sys.stderr)
        return 1
    owned = engine is None
    db_engine = engine or create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    try:
        report = run_retention(
            db_engine,
            settings,
            now=now or datetime.now(UTC),
            apply=args.apply,
            batch_size=args.batch_size,
        )
    finally:
        if owned:
            db_engine.dispose()
    if not args.apply:
        print("dry run: nothing was deleted (add --apply to delete)")
    for line in report.lines(applied=args.apply):
        print(line)
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
