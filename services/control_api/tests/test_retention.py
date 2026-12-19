"""Retention: what ages out goes, whole, and nothing else does (ADR 0039)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import retention
from app.models import (
    AuditEvent,
    AuthThrottle,
    BudgetPeriod,
    BudgetReservation,
    CostObservation,
    InferenceRequest,
    RoutingDecision,
    ShadowDecision,
    UpstreamAttempt,
    UsageObservation,
    UserSession,
)
from app.settings import Settings
from tests.conftest import Actor, ActorFactory, FakeClock, create_org, create_project
from tests.traffic import Call, add_policy_version, add_request, add_shadow, owner_of

TRACE_TABLES = (
    InferenceRequest,
    RoutingDecision,
    UpstreamAttempt,
    UsageObservation,
    CostObservation,
    BudgetReservation,
)


@pytest.fixture
def tenants(people: ActorFactory) -> list[dict[str, uuid.UUID]]:
    found = []
    for name in ("acme", "globex"):
        owner = people(f"{name}@example.com")
        org = create_org(owner, name)
        project = create_project(owner, org["id"])
        owner_ids = owner_of(org, project)
        found.append({"org_id": owner_ids["org_id"], "project_id": owner_ids["project_id"]})
    return found


def counts(engine: Engine) -> dict[str, int]:
    with Session(engine) as db:
        return {
            table.__tablename__: db.scalar(sa.select(sa.func.count()).select_from(table)) or 0
            for table in (*TRACE_TABLES, ShadowDecision)
        }


def traffic(engine: Engine, owner: dict[str, uuid.UUID], started_at: datetime, **extra: Any) -> Any:
    calls = [
        Call.failed("mock-slow"),
        Call(alias="mock-fast", reservation="0.001", offset_ms=40),
    ]
    with Session(engine) as db:
        return add_request(db, started_at=started_at, calls=calls, **owner, **extra)  # type: ignore[arg-type]


def test_old_traces_are_deleted_whole_and_recent_ones_kept(
    app: FastAPI,
    tenants: list[dict[str, uuid.UUID]],
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
) -> None:
    now = clock()
    acme, globex = tenants
    old = [
        traffic(engine, acme, now - timedelta(days=91)),
        traffic(engine, globex, now - timedelta(days=200)),
    ]
    recent = traffic(engine, acme, now - timedelta(days=89))
    stuck = traffic(engine, acme, now - timedelta(days=120), status="in_progress")
    with Session(engine) as db:
        version = add_policy_version(db, acme["org_id"], acme["project_id"], "shadow")
        add_shadow(db, old[0], version_id=version.id, would_select="a", served="b")
        add_shadow(db, recent, version_id=version.id, would_select="a", served="b")
    before = counts(engine)

    report = retention.run_retention(engine, settings, now=now, apply=True, batch_size=1)

    after = counts(engine)
    assert report.rows["inference_requests"] == 2
    assert report.rows["upstream_attempts"] == 4
    assert report.rows["usage_observations"] == 2  # the failed attempts reported none
    assert report.rows["cost_observations"] == 2
    assert report.rows["budget_reservations"] == 2
    assert report.rows["routing_decisions"] == 2
    assert report.rows["shadow_decisions"] == 1
    for table, deleted in report.rows.items():
        if table in before:
            assert after[table] == before[table] - deleted, table
    with Session(engine) as db:
        left = set(db.scalars(sa.select(InferenceRequest.id)))
        assert left == {recent.id, stuck.id}  # in progress: never touched
        # Nothing dangles: every attempt, decision and hold still has its request.
        assert set(db.scalars(sa.select(UpstreamAttempt.request_id))) <= left
        assert set(db.scalars(sa.select(RoutingDecision.id))) <= left
        assert set(db.scalars(sa.select(BudgetReservation.request_id))) <= left


def test_a_dry_run_counts_and_changes_nothing(
    app: FastAPI,
    tenants: list[dict[str, uuid.UUID]],
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
) -> None:
    now = clock()
    traffic(engine, tenants[0], now - timedelta(days=100))
    before = counts(engine)

    report = retention.run_retention(engine, settings, now=now, apply=False)

    assert counts(engine) == before
    assert report.rows["inference_requests"] == 1
    assert report.rows["upstream_attempts"] == 2
    assert report.lines(applied=False)[0].startswith("would delete")
    with Session(engine) as db:
        assert (
            db.scalar(sa.select(AuditEvent.id).where(AuditEvent.event == "retention.applied"))
            is None
        )


def test_each_organization_is_told_in_its_own_audit_log(
    app: FastAPI,
    tenants: list[dict[str, uuid.UUID]],
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
) -> None:
    now = clock()
    acme, globex = tenants
    for days in (95, 96):
        traffic(engine, acme, now - timedelta(days=days))
    traffic(engine, globex, now - timedelta(days=10))  # nothing of Globex's is old

    retention.run_retention(engine, settings, now=now, apply=True)

    with Session(engine) as db:
        rows = db.execute(
            sa.select(AuditEvent.org_id, AuditEvent.actor, AuditEvent.event_metadata).where(
                AuditEvent.event == "retention.applied"
            )
        ).all()
    assert [(org, actor) for org, actor, _ in rows] == [(acme["org_id"], "system:retention")]
    assert rows[0][2]["requests_deleted"] == 2
    assert rows[0][2]["trace_days"] == 90


def test_budget_periods_are_kept_so_spend_is_never_freed(
    app: FastAPI,
    people: ActorFactory,
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
) -> None:
    owner = people("owner@example.com")
    org = create_org(owner)
    project = create_project(owner, org["id"])
    response = owner.post(
        f"/api/v1/projects/{project['id']}/budgets",
        {"period": "monthly", "limit_usd": "10", "limit_mode": "hard"},
    )
    assert response.status_code == 201, response.text
    with Session(engine) as db, db.begin():
        db.add(
            BudgetPeriod(
                budget_id=uuid.UUID(response.json()["id"]),
                period_start=(clock() - timedelta(days=100)).date(),
                org_id=uuid.UUID(org["id"]),
                project_id=uuid.UUID(project["id"]),
                spent_usd=1,
                uncertain_usd=0,
                reserved_usd=0,
            )
        )
    traffic(engine, owner_of(org, project), clock() - timedelta(days=100))  # type: ignore[arg-type]

    retention.run_retention(engine, settings, now=clock(), apply=True)

    with Session(engine) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(BudgetPeriod)) == 1
        assert db.scalar(sa.select(sa.func.count()).select_from(CostObservation)) == 0


def test_ended_sessions_and_spent_throttle_windows_go(
    app: FastAPI, people: ActorFactory, engine: Engine, settings: Settings, clock: FakeClock
) -> None:
    people("alice@example.com")  # a session that expires after 12 hours
    gone = Actor(app, "alice@example.com")
    gone.login()
    assert gone.post("/api/v1/auth/logout").status_code == 204  # one that was signed out
    Actor(app, "x@example.com").login("wrong")  # a failed sign-in, counted

    clock.advance(days=29)
    early = retention.run_retention(engine, settings, now=clock(), apply=True)
    assert "sessions" not in early.rows  # ended 29 days ago: not yet
    assert early.rows["auth_throttles"] == 2  # Alice's sign-up and the failed sign-in

    clock.advance(days=2)
    bob = people("bob@example.com")  # a live session, and a fresh sign-up count
    report = retention.run_retention(engine, settings, now=clock(), apply=True)

    assert report.rows["sessions"] == 2  # Alice's: signed out, and expired, 31 days ago
    assert "auth_throttles" not in report.rows  # Bob's sign-up is still in its hour
    assert bob.get("/api/v1/me").status_code == 200
    with Session(engine) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(UserSession)) == 1
        assert db.scalar(sa.select(sa.func.count()).select_from(AuthThrottle)) == 1


def test_audit_events_are_kept_unless_a_window_is_set(
    app: FastAPI,
    tenants: list[dict[str, uuid.UUID]],
    engine: Engine,
    database_url: str,
    clock: FakeClock,
) -> None:
    from tests.conftest import make_settings

    # Audit rows take the database's clock, not the fake one.
    later = datetime.now(UTC) + timedelta(days=400)
    kept = retention.run_retention(engine, make_settings(database_url), now=later, apply=True)
    assert "audit_events" not in kept.rows

    windowed = make_settings(database_url, retention_audit_days=365)
    gone = retention.run_retention(engine, windowed, now=later, apply=True)
    assert gone.rows["audit_events"] >= 2  # each organization's creation


@pytest.mark.parametrize(
    ("name", "value"),
    [("retention_trace_days", 34), ("retention_audit_days", 364), ("retention_session_days", 0)],
)
def test_windows_have_floors(name: str, value: int, database_url: str) -> None:
    from pydantic import ValidationError

    from tests.conftest import make_settings

    with pytest.raises(ValidationError):
        make_settings(database_url, **{name: value})


def test_the_command_is_a_dry_run_unless_told(
    app: FastAPI,
    tenants: list[dict[str, uuid.UUID]],
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    traffic(engine, tenants[0], clock() - timedelta(days=100))

    assert retention.run([], settings=settings, engine=engine, now=clock()) == 0
    first = capsys.readouterr().out
    assert "dry run" in first
    assert "would delete 1 inference_requests" in first

    assert retention.run(["--apply"], settings=settings, engine=engine, now=clock()) == 0
    assert "deleted 1 inference_requests" in capsys.readouterr().out
    assert retention.run(["--apply"], settings=settings, engine=engine, now=clock()) == 0
    assert "nothing is past its retention window" in capsys.readouterr().out
