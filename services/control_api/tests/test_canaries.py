"""Policy canaries: who may run one, what the arms show, and when it is rolled back."""

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import canaries
from app.lab import worker
from app.models import AuditEvent, PolicyCanary, RoutingPolicy, RoutingPolicyVersion
from tests.conftest import (
    Actor,
    ActorFactory,
    FakeClock,
    add_member,
    create_org,
    create_project,
    error_of,
)
from tests.test_policies_api import catalog, document
from tests.traffic import Call, add_request, owner_of


@dataclass
class Setup:
    owner: Actor
    org: dict[str, Any]
    project: dict[str, Any]
    engine: Engine
    clock: FakeClock

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{self.project['id']}"

    def start(self, percent: int = 10, version: int = 2, **guardrails: Any) -> Any:
        body: dict[str, Any] = {"candidate_version": version, "percent": percent}
        if guardrails:
            body["guardrails"] = guardrails
        return self.owner.post(f"{self.base}/policies/cheap-first/canaries", body)

    def started(self, percent: int = 10, **guardrails: Any) -> uuid.UUID:
        response = self.start(percent, **guardrails)
        assert response.status_code == 201, response.text
        return uuid.UUID(response.json()["id"])

    def get(self, canary: uuid.UUID) -> dict[str, Any]:
        response = self.owner.get(f"{self.base}/canaries/{canary}")
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    def traffic(
        self,
        canary: uuid.UUID,
        arm: str,
        count: int,
        *,
        failed: int = 0,
        duration_ms: int = 100,
        cost: str = "0.00001",
        at: datetime | None = None,
        status: str | None = None,
    ) -> None:
        """``count`` requests served by one arm, the first ``failed`` of them failing."""
        started = at or self.clock()
        with Session(self.engine) as db:
            for i in range(count):
                broken = i < failed
                add_request(
                    db,
                    **owner_of(self.org, self.project),
                    started_at=started,
                    calls=[Call.failed("fast")] if broken else [Call(alias="fast", cost=cost)],
                    error_code="UPSTREAM_UNAVAILABLE" if broken else None,
                    duration_ms=duration_ms + i % 5,
                    status=status,
                    canary=(canary, arm),
                )

    def check(self) -> dict[uuid.UUID, str | None]:
        return canaries.check_running(self.engine, self.clock())

    def events(self, prefix: str = "canary.") -> list[AuditEvent]:
        with Session(self.engine) as db:
            rows = db.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at)).all()
            return [row for row in rows if row.event.startswith(prefix)]

    def active_version(self) -> int:
        with Session(self.engine) as db:
            return db.scalars(
                select(RoutingPolicyVersion.version)
                .join(RoutingPolicy, RoutingPolicy.active_version_id == RoutingPolicyVersion.id)
                .where(RoutingPolicy.name == "cheap-first")
            ).one()


@pytest.fixture
def setup(people: ActorFactory, engine: Engine, clock: FakeClock) -> Setup:
    owner = people("owner@acme.example")
    org = create_org(owner, "Acme")
    project = create_project(owner, org["id"], "Support")
    catalog(owner, org["id"], project["id"], "fast", "cheap")
    made = Setup(owner, org, project, engine, clock)
    loose = document(aliases=("fast", "cheap"))
    loose["constraints"]["deadline_ms"] = 26000
    for doc in (document(), document(aliases=("cheap", "fast")), loose):
        assert owner.post(f"{made.base}/policies", {"document": doc}).status_code == 201
    activated = owner.post(f"{made.base}/policies/cheap-first/versions/1/activate")
    assert activated.status_code == 200
    return made


# --- starting ---------------------------------------------------------------------------------


def test_a_canary_starts_unwatched_and_is_served_after_the_first_check(setup: Setup) -> None:
    response = setup.start(25)

    assert response.status_code == 201
    body = response.json()
    assert (body["baseline_version"], body["candidate_version"], body["percent"]) == (1, 2, 25)
    assert body["status"] == "running"
    assert body["guardrails"]["min_samples"] == 50
    assert body["comparison"]["state"] == "collecting"
    assert body["comparison"]["baseline"]["failure_rate"] is None
    assert body["candidate_served"] is False  # nobody has checked the guardrails yet

    setup.check()
    assert setup.get(uuid.UUID(body["id"]))["candidate_served"] is True

    setup.clock.advance(seconds=121)  # the watch died
    assert setup.get(uuid.UUID(body["id"]))["candidate_served"] is False
    assert setup.active_version() == 1  # a canary never moves the pointer


def test_a_candidate_that_loosens_a_constraint_is_refused(setup: Setup) -> None:
    error = error_of(setup.start(version=3), 400, "INVALID_REQUEST")

    assert "constraints.deadline_ms" in error["message"]
    assert setup.events() == []


@pytest.mark.parametrize("percent", [0, 51, 100])
def test_the_share_is_bounded(setup: Setup, percent: int) -> None:
    error_of(setup.start(percent), 400, "INVALID_REQUEST")


def test_what_cannot_be_a_candidate(setup: Setup) -> None:
    error_of(setup.start(version=1), 409, "CONFLICT")  # the active version itself
    error_of(setup.start(version=9), 404, "NOT_FOUND")
    setup.started()
    error_of(setup.start(), 409, "CONFLICT")  # one at a time


def test_the_database_allows_one_running_canary_per_policy(setup: Setup) -> None:
    setup.started()
    with Session(setup.engine) as db:
        row = db.scalars(select(PolicyCanary)).one()
        values = {
            c.key: getattr(row, c.key) for c in PolicyCanary.__table__.columns if c.key != "id"
        }
        db.add(PolicyCanary(**values))
        with pytest.raises(Exception, match="UNIQUE"):
            db.flush()


# --- who may ----------------------------------------------------------------------------------


def test_only_those_who_publish_policies_run_canaries(setup: Setup, people: ActorFactory) -> None:
    canary = setup.started()
    engineer, viewer = people("engineer@acme.example"), people("viewer@acme.example")
    add_member(setup.owner, setup.org["id"], engineer.email, "engineer")
    add_member(setup.owner, setup.org["id"], viewer.email, "viewer")
    url = f"{setup.base}/canaries/{canary}"

    assert engineer.get(url).status_code == 200
    assert engineer.get(f"{setup.base}/policies/cheap-first/canaries").status_code == 200
    error_of(viewer.get(url), 403, "FORBIDDEN")
    for refused in (
        engineer.post(
            f"{setup.base}/policies/cheap-first/canaries", {"candidate_version": 2, "percent": 5}
        ),
        engineer.patch(url, {"percent": 20}),
        engineer.post(f"{url}/promote", {}),
        engineer.post(f"{url}/stop"),
    ):
        error_of(refused, 403, "FORBIDDEN")


def test_another_organizations_canary_does_not_exist(setup: Setup, people: ActorFactory) -> None:
    canary = setup.started()
    outsider = people("owner@globex.example")
    theirs = create_project(outsider, create_org(outsider, "Globex")["id"], "Search")

    for project_id in (setup.project["id"], theirs["id"]):
        url = f"/api/v1/projects/{project_id}/canaries/{canary}"
        error_of(outsider.get(url), 404, "NOT_FOUND")
        error_of(outsider.patch(url, {"percent": 20}), 404, "NOT_FOUND")
        error_of(outsider.post(f"{url}/promote", {}), 404, "NOT_FOUND")
        error_of(outsider.post(f"{url}/stop"), 404, "NOT_FOUND")
    error_of(outsider.get(f"{setup.base}/policies/cheap-first/canaries"), 404, "NOT_FOUND")


# --- the guardrails ---------------------------------------------------------------------------


def test_a_failing_candidate_is_rolled_back_with_the_reason(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 60, failed=1)
    setup.traffic(canary, "candidate", 12, failed=8)

    assert setup.check() == {canary: "GUARDRAIL_FAILURE_RATE"}

    body = setup.get(canary)
    assert body["status"] == "rolled_back"
    assert body["end_reason"] == "GUARDRAIL_FAILURE_RATE"
    assert body["candidate_served"] is False
    assert body["comparison"]["breaches"] == ["FAILURE_RATE"]
    assert body["comparison"]["candidate"]["failures_by_code"] == {"UPSTREAM_UNAVAILABLE": 8}
    assert body["comparison"]["failure_rate_difference_interval"]["lower"] > 0
    assert setup.active_version() == 1
    rolled_back = setup.events("canary.rolled_back")
    assert [event.actor for event in rolled_back] == ["system:canary-watch"]
    assert rolled_back[0].event_metadata["breaches"] == ["FAILURE_RATE"]
    assert setup.check() == {}  # ended is ended


def test_a_difference_within_the_noise_is_not_a_breach(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 60, failed=2)
    setup.traffic(canary, "candidate", 20, failed=2)  # 10% against 3.3%, on 20 requests

    assert setup.check() == {canary: None}
    comparison = setup.get(canary)["comparison"]
    assert comparison["state"] == "collecting"
    assert comparison["failure_rate_difference"] > 0.02
    assert comparison["failure_rate_difference_interval"]["lower"] < 0


def test_a_handful_of_requests_judges_nothing(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 60)
    setup.traffic(canary, "candidate", 9, failed=9)

    assert setup.check() == {canary: None}


def test_a_slow_candidate_is_rolled_back(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 60, duration_ms=100)
    setup.traffic(canary, "candidate", 50, duration_ms=400)

    assert setup.check() == {canary: "GUARDRAIL_LATENCY_P95"}
    comparison = setup.get(canary)["comparison"]
    assert comparison["latency_limit_ms"] == 156  # 1.5 x the baseline's p95 of 104
    assert comparison["slower_than_limit_share"] == 1.0


def test_a_few_slow_requests_are_what_a_p95_allows(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 60, duration_ms=100)
    setup.traffic(canary, "candidate", 57, duration_ms=100)
    setup.traffic(canary, "candidate", 3, duration_ms=900)

    assert setup.check() == {canary: None}
    assert setup.get(canary)["comparison"]["state"] == "within_guardrails"


def test_an_expensive_candidate_is_rolled_back_unless_cost_is_not_judged(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 50, cost="0.00001")
    setup.traffic(canary, "candidate", 50, cost="0.00003")

    assert setup.check() == {canary: "GUARDRAIL_MEAN_COST"}
    assert setup.get(canary)["comparison"]["mean_cost_ratio"] == 3.0

    relaxed = setup.started(max_mean_cost_ratio=None)
    setup.traffic(relaxed, "baseline", 50, cost="0.00001")
    setup.traffic(relaxed, "candidate", 50, cost="0.00003")
    assert setup.check() == {relaxed: None}


def test_cancelled_and_unfinished_requests_are_shown_and_not_judged(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "candidate", 30, status="cancelled")
    setup.traffic(canary, "candidate", 2, status="in_progress")

    candidate = setup.get(canary)["comparison"]["candidate"]
    assert (candidate["finished"], candidate["cancelled"], candidate["in_progress"]) == (0, 30, 2)
    assert candidate["failure_rate"] is None
    assert candidate["failure_rate_interval"] == {"lower": 0.0, "upper": 1.0}


# --- stages, promotion and stopping -----------------------------------------------------------


def test_a_new_share_starts_a_new_stage(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "baseline", 60)
    setup.traffic(canary, "candidate", 60, failed=30)
    setup.clock.advance(minutes=1)

    changed = setup.owner.patch(f"{setup.base}/canaries/{canary}", {"percent": 30})

    assert changed.status_code == 200
    assert changed.json()["percent"] == 30
    assert changed.json()["comparison"]["candidate"]["finished"] == 0
    # The same share again changes nothing, so it does not restart the stage.
    setup.clock.advance(minutes=1)
    again = setup.owner.patch(f"{setup.base}/canaries/{canary}", {"percent": 30})
    assert again.json()["stage_started_at"] == changed.json()["stage_started_at"]
    assert len(setup.events("canary.percent_changed")) == 1


def test_promotion_needs_evidence_or_an_explicit_acceptance(setup: Setup) -> None:
    canary = setup.started()
    url = f"{setup.base}/canaries/{canary}/promote"

    error = error_of(setup.owner.post(url, {}), 409, "CONFLICT")
    assert "not enough evidence" in error["message"].lower()
    assert setup.active_version() == 1

    setup.traffic(canary, "baseline", 50)
    setup.traffic(canary, "candidate", 50)
    promoted = setup.owner.post(url, {})

    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "promoted"
    assert setup.active_version() == 2
    (event,) = setup.events("canary.promoted")
    assert event.event_metadata["evidence"] == "within_guardrails"
    assert setup.events("canary.stopped") == []  # moving the pointer did not end it twice
    error_of(setup.owner.post(url, {}), 409, "CONFLICT")


def test_insufficient_evidence_can_be_accepted_but_a_breach_cannot(setup: Setup) -> None:
    accept = {"accept_insufficient_evidence": True}
    breached = setup.started()
    setup.traffic(breached, "baseline", 60)
    setup.traffic(breached, "candidate", 20, failed=15)
    error = error_of(
        setup.owner.post(f"{setup.base}/canaries/{breached}/promote", accept), 409, "CONFLICT"
    )
    assert "FAILURE_RATE" in error["message"]
    assert setup.owner.post(f"{setup.base}/canaries/{breached}/stop").status_code == 200

    thin = setup.started()
    assert (
        setup.owner.post(f"{setup.base}/canaries/{thin}/promote", accept).json()["status"]
        == "promoted"
    )
    (event,) = setup.events("canary.promoted")
    assert event.event_metadata["evidence"] == "collecting"  # the audit log says so


def test_a_stopped_canary_keeps_what_was_known(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "candidate", 5)

    stopped = setup.owner.post(f"{setup.base}/canaries/{canary}/stop")

    assert stopped.json()["status"] == "stopped"
    assert stopped.json()["comparison"]["candidate"]["finished"] == 5
    assert setup.active_version() == 1
    error_of(setup.owner.post(f"{setup.base}/canaries/{canary}/stop"), 409, "CONFLICT")


def test_moving_the_policy_ends_its_canary(setup: Setup) -> None:
    canary = setup.started()

    moved = setup.owner.post(f"{setup.base}/policies/cheap-first/versions/3/activate")

    assert moved.status_code == 200
    assert setup.get(canary)["end_reason"] == "POLICY_MOVED"
    (event,) = setup.events("canary.stopped")
    assert event.event_metadata["reason"] == "POLICY_MOVED"


def test_activating_the_version_already_active_leaves_the_canary(setup: Setup) -> None:
    canary = setup.started()

    setup.owner.post(f"{setup.base}/policies/cheap-first/versions/1/activate")

    assert setup.get(canary)["status"] == "running"


def test_the_list_is_newest_first_and_paged(setup: Setup) -> None:
    first = setup.started()
    setup.owner.post(f"{setup.base}/canaries/{first}/stop")
    setup.clock.advance(minutes=1)
    second = setup.started()

    page = setup.owner.get(f"{setup.base}/policies/cheap-first/canaries?limit=1").json()

    assert page["total"] == 2
    assert [row["id"] for row in page["data"]] == [str(second)]


def test_a_request_shows_the_arm_that_served_it(setup: Setup) -> None:
    canary = setup.started()
    setup.traffic(canary, "candidate", 1)
    setup.clock.advance(minutes=1)

    listed = setup.owner.get(f"/api/v1/organizations/{setup.org['id']}/requests").json()

    (row,) = listed["data"]
    assert row["canary"] == {"id": str(canary), "arm": "candidate"}


# --- the watch --------------------------------------------------------------------------------


def test_one_unreadable_canary_does_not_stop_the_others(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = setup.started()

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the ledger did not answer")

    monkeypatch.setattr(canaries, "compare", broken)

    assert setup.check() == {}
    assert canary is not None
    monkeypatch.undo()
    # Unchecked, so not served: the failure cannot hide a bad candidate.
    assert setup.get(canary)["candidate_served"] is False


def test_the_worker_watches_until_told_to_stop(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopping = threading.Event()
    seen: list[datetime] = []

    def check(_engine: Engine, now: datetime) -> None:
        seen.append(now)
        if len(seen) == 1:
            raise RuntimeError("one bad round")
        stopping.set()

    monkeypatch.setattr(worker, "check_running", check)
    monkeypatch.setattr(worker, "readiness_checks", lambda _engine: {"migrations": "ok"})
    thread = threading.Thread(
        target=worker.watch_canaries, args=(setup.engine, stopping, 0.01), daemon=True
    )
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert len(seen) == 2
    assert seen[1] - seen[0] < timedelta(seconds=5)
