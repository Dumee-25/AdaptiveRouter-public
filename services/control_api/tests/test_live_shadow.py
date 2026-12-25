"""Live shadow approvals and what the calls showed (ADR 0048)."""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import retention
from app.models import (
    AuditEvent,
    LiveShadowConfig,
    LiveShadowDay,
    LiveShadowResult,
    RoutingPolicyVersion,
)
from app.settings import Settings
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

APPROVAL: dict[str, Any] = {
    "sample_percent": 20,
    "daily_limit_usd": "2.5",
    "expires_in_days": 7,
    "confirm_billable": True,
    "confirm_content_sharing": True,
}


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

    @property
    def url(self) -> str:
        return f"{self.base}/live-shadow"

    def shadow(self, version: int) -> None:
        body = {"policy": "cheap-first", "version": version}
        assert self.owner.put(f"{self.base}/shadow-policy", body).status_code == 200

    def approve(self, **changes: Any) -> Any:
        return self.owner.put(self.url, {**APPROVAL, **changes})

    def version_id(self, number: int) -> uuid.UUID:
        with Session(self.engine) as db:
            return db.scalars(
                select(RoutingPolicyVersion.id).where(
                    RoutingPolicyVersion.project_id == uuid.UUID(self.project["id"]),
                    RoutingPolicyVersion.version == number,
                )
            ).one()

    def config(self) -> LiveShadowConfig | None:
        with Session(self.engine) as db:
            return db.scalars(select(LiveShadowConfig)).one_or_none()

    def events(self) -> list[tuple[str, Any]]:
        with Session(self.engine) as db:
            rows = db.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at)).all()
            return [
                (row.event, row.event_metadata.get("reason"))
                for row in rows
                if row.event.startswith("live_shadow.")
            ]

    def result(self, count: int = 1, **values: Any) -> None:
        """``count`` results as the gateway writes them; both routes succeeded by default."""
        row: dict[str, Any] = {
            "org_id": uuid.UUID(self.org["id"]),
            "project_id": uuid.UUID(self.project["id"]),
            "config_id": uuid.uuid4(),
            "policy_version_id": self.version_id(2),
            "task_class": "general",
            "streamed": False,
            "outcome": "succeeded",
            "served_alias": "fast",
            "served_succeeded": True,
            "served_latency_ms": 100,
            "served_cost_usd": Decimal("0.0002"),
            "served_cost_uncertain": False,
            "shadow_alias": "cheap",
            "shadow_latency_ms": 140,
            "shadow_cost_usd": Decimal("0.0001"),
            "shadow_cost_uncertain": False,
            "answers_match": True,
            "created_at": self.clock() - timedelta(minutes=5),
            **values,
        }
        with Session(self.engine) as db:
            for _ in range(count):
                db.add(LiveShadowResult(request_id=f"req_{uuid.uuid4().hex}", **row))
            db.commit()

    def report(self, query: str = "", actor: Actor | None = None) -> dict[str, Any]:
        response = (actor or self.owner).get(f"{self.base}/insights/live-shadow{query}")
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body


@pytest.fixture
def setup(people: ActorFactory, engine: Engine, clock: FakeClock) -> Setup:
    owner = people("owner@acme.example")
    org = create_org(owner, "Acme")
    project = create_project(owner, org["id"], "Support")
    catalog(owner, org["id"], project["id"], "fast", "cheap")
    made = Setup(owner, org, project, engine, clock)
    for aliases in (("fast", "cheap"), ("cheap", "fast"), ("cheap",)):
        doc = {"document": document(aliases=aliases)}
        assert owner.post(f"{made.base}/policies", doc).status_code == 201
    return made


# --- approving --------------------------------------------------------------------------------


def test_an_approval_is_for_the_current_shadow_version(setup: Setup) -> None:
    setup.shadow(2)

    response = setup.approve()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["approval"]["policy"]["version"] == 2
    assert body["approval"]["sample_percent"] == 20
    assert body["approval"]["daily_limit_usd"] == "2.5"
    assert body["approval"]["expired"] is False
    assert (body["calls_today"], body["spent_today_usd"]) == (0, "0")
    config = setup.config()
    assert config is not None
    assert config.policy_version_id == setup.version_id(2)
    assert setup.events() == [("live_shadow.approved", None)]
    assert setup.owner.get(setup.url).json() == body


def test_without_a_shadow_policy_there_is_nothing_to_approve(setup: Setup) -> None:
    error_of(setup.approve(), status=409, code="CONFLICT")
    assert setup.config() is None


@pytest.mark.parametrize(
    "changes",
    [
        {"confirm_billable": False},
        {"confirm_content_sharing": False},
        {"sample_percent": 0},
        {"sample_percent": 51},
        {"daily_limit_usd": "0"},
        {"daily_limit_usd": "1000.01"},
        {"expires_in_days": 31},
        {"surprise": 1},
    ],
)
def test_what_an_approval_must_say(setup: Setup, changes: dict[str, Any]) -> None:
    setup.shadow(2)

    error = error_of(setup.approve(**changes), status=400, code="INVALID_REQUEST")

    assert next(iter(changes)) in error["message"]
    assert setup.config() is None


def test_approving_again_replaces_it_with_a_new_sample(setup: Setup) -> None:
    setup.shadow(2)
    setup.approve()
    first = setup.config()

    assert setup.approve(sample_percent=5).json()["approval"]["sample_percent"] == 5

    second = setup.config()
    assert first is not None
    assert second is not None
    assert first.id != second.id


def test_an_approval_expires(setup: Setup) -> None:
    setup.shadow(2)
    setup.approve(expires_in_days=1)

    setup.clock.advance(hours=24)

    # Sessions end sooner than approvals, so sign in again to look.
    setup.owner.login()
    assert setup.owner.get(setup.url).json()["approval"]["expired"] is True


@pytest.mark.parametrize("move", ["another version", "cleared"])
def test_moving_the_shadow_policy_ends_it_for_good(setup: Setup, move: str) -> None:
    setup.shadow(2)
    setup.approve()

    if move == "cleared":
        assert setup.owner.delete(f"{setup.base}/shadow-policy").status_code == 200
    else:
        setup.shadow(3)

    assert setup.config() is None
    assert setup.events()[-1] == ("live_shadow.ended", "SHADOW_POLICY_MOVED")
    setup.shadow(2)  # back again: still nobody approved it
    assert setup.owner.get(setup.url).json()["approval"] is None


def test_setting_the_same_shadow_version_again_keeps_it(setup: Setup) -> None:
    setup.shadow(2)
    setup.approve()

    setup.shadow(2)

    assert setup.config() is not None


def test_ending_it(setup: Setup) -> None:
    setup.shadow(2)
    setup.approve()

    response = setup.owner.delete(setup.url)

    assert response.status_code == 200
    assert response.json()["approval"] is None
    assert setup.events()[-1] == ("live_shadow.ended", "ENDED")
    assert setup.owner.delete(setup.url).status_code == 200  # nothing left to end
    assert len(setup.events()) == 2


def test_todays_use_is_the_gateways_count(setup: Setup) -> None:
    today = setup.clock().date()
    with Session(setup.engine) as db:
        for day, spent, calls in ((today, "0.75", 3), (today - timedelta(days=1), "9", 99)):
            db.add(
                LiveShadowDay(
                    project_id=uuid.UUID(setup.project["id"]),
                    org_id=uuid.UUID(setup.org["id"]),
                    day=day,
                    spent_usd=Decimal(spent),
                    calls=calls,
                    updated_at=setup.clock(),
                )
            )
        db.commit()

    body = setup.owner.get(setup.url).json()

    assert (body["calls_today"], body["spent_today_usd"]) == (3, "0.75")


# --- who may ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "approves", "reads"),
    [
        ("admin", True, True),
        ("engineer", False, True),
        ("analyst", False, True),
        ("viewer", False, False),
    ],
)
def test_who_may_approve_and_read(
    setup: Setup, people: ActorFactory, role: str, approves: bool, reads: bool
) -> None:
    setup.shadow(2)
    member = people(f"{role}@acme.example")
    add_member(setup.owner, setup.org["id"], member.email, role)

    assert member.get(setup.url).status_code == (200 if reads else 403)
    assert member.put(setup.url, APPROVAL).status_code == (200 if approves else 403)
    assert member.delete(setup.url).status_code == (200 if approves else 403)


def test_a_viewer_sees_the_comparison_without_cost(setup: Setup, people: ActorFactory) -> None:
    setup.shadow(2)
    setup.result(3)
    viewer = people("viewer@acme.example")
    add_member(setup.owner, setup.org["id"], viewer.email, "viewer")

    body = setup.report(actor=viewer)

    assert body["called"] == 3
    assert body["cost"] is None


def test_another_organization_gets_not_found(setup: Setup, people: ActorFactory) -> None:
    setup.shadow(2)
    setup.approve()
    stranger = people("stranger@globex.example")
    create_org(stranger, "Globex")

    for response in (
        stranger.get(setup.url),
        stranger.put(setup.url, APPROVAL),
        stranger.delete(setup.url),
        stranger.get(f"{setup.base}/insights/live-shadow"),
    ):
        error_of(response, status=404, code="NOT_FOUND")
    assert setup.config() is not None


# --- the report -------------------------------------------------------------------------------


def test_the_report_pairs_both_routes(setup: Setup) -> None:
    setup.shadow(2)
    setup.result(20)
    setup.result(4, answers_match=False, served_latency_ms=100, shadow_latency_ms=90)
    failed = {"shadow_latency_ms": None, "answers_match": None, "reason": "UPSTREAM_ERROR"}
    setup.result(5, outcome="failed", shadow_cost_uncertain=True, **failed)
    setup.result(1, served_succeeded=False, served_latency_ms=None, answers_match=None)
    never = {"shadow_latency_ms": None, "shadow_cost_usd": None, "answers_match": None}
    setup.result(2, outcome="skipped", reason="DAILY_LIMIT", **never)
    setup.result(1, outcome="skipped", reason="NOT_PERMITTED", **never)

    body = setup.report()

    assert body["provenance"] == "measured"
    assert body["shadow_policy"]["version"] == 2
    assert (body["sampled"], body["called"], body["truncated"]) == (33, 30, False)
    assert body["skipped"] == [
        {"code": "DAILY_LIMIT", "count": 2},
        {"code": "NOT_PERMITTED", "count": 1},
    ]
    failures = body["failures"]
    assert (failures["served_failed"], failures["shadow_failed"]) == (1, 5)
    assert (failures["only_served_failed"], failures["only_shadow_failed"]) == (1, 5)
    assert failures["rate_difference"] == pytest.approx(4 / 30)
    interval = failures["rate_difference_interval"]
    assert interval["lower"] < 4 / 30 < interval["upper"]
    assert failures["p_value"] == pytest.approx(0.21875)  # 6 disagreements, 1 one way
    assert failures["shadow_codes"] == [{"code": "UPSTREAM_ERROR", "count": 5}]
    latency = body["latency"]
    assert latency["pairs"] == 24
    assert (latency["served_median_ms"], latency["shadow_median_ms"]) == (100, 140)
    assert latency["median_difference_ms"] == 40
    assert latency["median_difference_interval"] is not None
    cost = body["cost"]
    assert (cost["pairs"], cost["uncertain_pairs"]) == (30, 5)
    assert (cost["served_usd"], cost["shadow_usd"], cost["difference_usd"]) == (
        "0.006",
        "0.003",
        "-0.003",
    )
    answers = body["answers"]
    assert (answers["compared"], answers["matched"]) == (24, 20)
    assert answers["agreement_interval"]["lower"] < 20 / 24 < answers["agreement_interval"]["upper"]
    assert body["routes"] == [
        {"served_alias": "fast", "shadow_alias": "cheap", "pairs": 30, "shadow_failed": 5}
    ]
    assert any("not quality" in caveat for caveat in body["caveats"])


def test_an_empty_report_claims_nothing(setup: Setup) -> None:
    body = setup.report()

    assert body["shadow_policy"] is None
    assert (body["sampled"], body["called"]) == (0, 0)
    assert body["failures"]["rate_difference"] is None
    assert body["failures"]["p_value"] is None
    assert body["latency"]["median_difference_ms"] is None
    assert body["answers"]["agreement"] is None


def test_versions_are_not_mixed(setup: Setup) -> None:
    setup.shadow(3)
    setup.result(2, policy_version_id=setup.version_id(3))
    setup.result(5, policy_version_id=setup.version_id(2))

    assert setup.report()["called"] == 2
    earlier = setup.report(f"?shadow_version_id={setup.version_id(2)}")
    assert (earlier["called"], earlier["shadow_policy"]["version"]) == (5, 2)


def test_the_window_bounds_the_report(setup: Setup) -> None:
    setup.shadow(2)
    setup.result(2)
    setup.result(3, created_at=setup.clock() - timedelta(days=2))

    assert setup.report()["called"] == 2


# --- retention --------------------------------------------------------------------------------


def test_results_and_days_age_out_with_the_traces(setup: Setup, settings: Settings) -> None:
    now = setup.clock()
    old = now - timedelta(days=settings.retention_trace_days + 1)
    setup.result(2, created_at=old)
    setup.result(1)
    with Session(setup.engine) as db:
        for day in (old.date(), now.date()):
            db.add(
                LiveShadowDay(
                    project_id=uuid.UUID(setup.project["id"]),
                    org_id=uuid.UUID(setup.org["id"]),
                    day=day,
                    spent_usd=Decimal(1),
                    calls=1,
                    updated_at=now,
                )
            )
        db.commit()

    report = retention.run_retention(setup.engine, settings, now=now, apply=True)

    assert report.rows["live_shadow_results"] == 2
    assert report.rows["live_shadow_days"] == 1
    with Session(setup.engine) as db:
        assert len(db.scalars(select(LiveShadowResult)).all()) == 1
        assert [row.day for row in db.scalars(select(LiveShadowDay))] == [now.date()]
