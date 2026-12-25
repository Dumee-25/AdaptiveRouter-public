"""Tenax Lab's routes and worker: success, the role boundary, the cross-tenant case."""

import csv
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from adaptive_router import decide
from adaptive_router.snapshots import RoutingSnapshotDocument
from adaptive_router.validation import parse_policy
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from tenax_security.lab_data import lab_opener_from_config

from app.lab import runs, workloads
from app.lab.runs import WorkerContext
from app.lab.workloads import routing_request
from app.main import create_app
from app.models import (
    AuditEvent,
    BenchmarkRun,
    EvaluationRun,
    InferenceRequest,
    Organization,
    Project,
    QualityGateResult,
    RoutingDecision,
)
from app.settings import Settings
from tests.conftest import Actor, ActorFactory, FakeClock, FakeProber, add_member, error_of
from tests.factories import add_alias, add_deployment, add_provider
from tests.lab_support import FakeLabGateway, db_snapshot, policy_document, publish

OPENER = lab_opener_from_config(
    private_keys_json=None, dev_secret="test-only-placeholder", allow_dev_key=True
)
TASK_CLASSES = ["general", "classify", "summarize", "extract"]
LABELS = {
    "My card was charged twice.": "billing",
    "I cannot sign in.": "account",
    "The app crashes on start.": "technical",
    "Where is your office?": "other",
}


@pytest.fixture
def gateway(engine: Engine) -> FakeLabGateway:
    return FakeLabGateway(engine)


@pytest.fixture
def app(
    engine: Engine,
    settings: Settings,
    clock: FakeClock,
    prober: FakeProber,
    gateway: FakeLabGateway,
) -> Iterator[FastAPI]:
    application = create_app(
        settings, engine=engine, clock=clock, prober=prober, lab_gateway=gateway
    )
    with TestClient(application):
        yield application


@dataclass
class Lab:
    owner: Actor
    admin: Actor
    engineer: Actor
    analyst: Actor
    viewer: Actor
    outsider: Actor
    org_id: str
    project_id: str
    deployments: dict[str, UUID]


@pytest.fixture
def lab(people: ActorFactory, engine: Engine) -> Lab:
    owner = people("owner@example.com")
    org = owner.post("/api/v1/organizations", {"name": "Acme"}).json()
    project = owner.post(
        "/api/v1/projects",
        {"organization_id": org["id"], "name": "support", "task_classes": TASK_CLASSES},
    ).json()
    actors = {}
    for role in ("admin", "engineer", "analyst", "viewer"):
        actors[role] = people(f"{role}@example.com")
        add_member(owner, org["id"], f"{role}@example.com", role)
    outsider = people("outsider@example.com")
    outsider.post("/api/v1/organizations", {"name": "Other"})

    with Session(engine) as session, session.begin():
        organization = session.get(Organization, UUID(org["id"]))
        row = session.get(Project, UUID(project["id"]))
        assert organization is not None
        assert row is not None
        mock = add_provider(session, organization, "mock-llm", vendor="mock")
        ollama = add_provider(
            session,
            organization,
            "ollama",
            vendor="ollama",
            base_url="http://host.docker.internal:11434",
        )
        made = {
            "cheap": add_deployment(
                session,
                organization,
                mock,
                "cheap",
                rate=("0.10", "0.40"),
                latency=(900, "10"),
                reliability=0.8,
            ),
            "quick": add_deployment(
                session,
                organization,
                mock,
                "quick",
                rate=("1.00", "2.00"),
                latency=(150, "5"),
                reliability=0.99,
            ),
            "local": add_deployment(
                session,
                organization,
                ollama,
                "local",
                rate=("0.01", "0.01"),
                latency=(2000, "30"),
                reliability=0.9,
            ),
        }
        for alias, deployment in made.items():
            add_alias(session, row, alias, deployment)
        ids = {alias: deployment.id for alias, deployment in made.items()}
    publish(engine, UUID(project["id"]), policy_document("base", ["cheap", "quick", "local"]))
    return Lab(
        owner=owner,
        admin=actors["admin"],
        engineer=actors["engineer"],
        analyst=actors["analyst"],
        viewer=actors["viewer"],
        outsider=outsider,
        org_id=org["id"],
        project_id=project["id"],
        deployments=ids,
    )


def work(engine: Engine, gateway: FakeLabGateway, *, opener: Any = OPENER) -> str | None:
    """Run the oldest queued run as the worker would. Returns its final status."""
    context = WorkerContext(
        engine=engine, gateway=gateway, opener=opener, clock=lambda: datetime.now(UTC)
    )
    claimed = runs.claim(engine, datetime.now(UTC))
    if claimed is None:
        return None
    return runs.execute(*claimed, context)


def simulated(**extra: Any) -> dict[str, Any]:
    return {
        "kind": "simulated",
        "name": "cost vs latency",
        "workload": {"name": "support-mix", "version": 1},
        "policies": [{"name": "base"}],
        "baselines": [{"strategy": "fastest"}, {"strategy": "fixed", "alias": "quick"}],
        "seed": 11,
        "repetitions": 2,
        **extra,
    }


def audit_events(engine: Engine, event: str) -> list[AuditEvent]:
    with Session(engine) as session:
        return list(session.scalars(select(AuditEvent).where(AuditEvent.event == event)))


# --- workloads ------------------------------------------------------------------------------


def test_workloads_are_listed_for_lab_readers_only(lab: Lab) -> None:
    url = f"/api/v1/projects/{lab.project_id}/lab/workloads"
    body = lab.analyst.get(url).json()
    assert body["total"] == 3
    assert all(item["synthetic"] for item in body["data"])
    error_of(lab.viewer.get(url), 403, "FORBIDDEN")
    error_of(lab.outsider.get(url), 404, "NOT_FOUND")


# --- simulated runs -------------------------------------------------------------------------


def test_a_simulated_run_reports_exports_and_reruns_to_the_same_digest(
    lab: Lab, engine: Engine, gateway: FakeLabGateway
) -> None:
    created = lab.engineer.post(f"/api/v1/projects/{lab.project_id}/lab/benchmarks", simulated())
    assert created.status_code == 202, created.text
    run = created.json()
    assert (run["status"], run["label"], run["seed"]) == ("queued", "simulated", 11)
    assert [p["key"] for p in run["policies"]] == ["p1", "b1", "b2"]
    assert run["policies"][1]["kind"] == "baseline"

    assert work(engine, gateway) == "succeeded"
    assert gateway.calls == []  # a simulation calls nothing

    detail = lab.analyst.get(f"/api/v1/lab/benchmarks/{run['id']}").json()
    report = detail["report"]
    assert detail["status"] == "succeeded"
    assert report["label"] == "simulated"
    assert report["workload"]["name"] == "support-mix"
    assert report["sample_size"] == run["sample_size"]
    assert [p["key"] for p in report["policies"]] == ["p1", "b1", "b2"]
    eligibility = report["policies"][0]["eligibility"]
    assert (eligibility["deadline_ms"], eligibility["quality_gates"]) == (20000, [])
    assert eligibility["unknown_price_behavior"] == "reject"
    assert report["results_digest"] == detail["results_digest"]

    results = lab.analyst.get(f"/api/v1/lab/benchmarks/{run['id']}/results?limit=100").json()
    assert results["total"] == run["sample_size"] * 3
    assert {row["measurement"] for row in results["data"]} == {"simulated"}

    exported = lab.analyst.get(f"/api/v1/lab/benchmarks/{run['id']}/export?format=csv")
    assert exported.headers["content-type"].startswith("text/csv")
    lines = list(csv.reader(io.StringIO(exported.text)))
    assert len(lines) == results["total"] + 1
    assert {line[0] for line in lines[1:]} == {"simulated"}
    document = json.loads(
        lab.analyst.get(f"/api/v1/lab/benchmarks/{run['id']}/export?format=json").text
    )
    assert document["run"]["report"]["results_digest"] == detail["results_digest"]
    assert set(document["run"]["policy_documents"]) == {"p1", "b1", "b2"}

    again = lab.engineer.post(f"/api/v1/lab/benchmarks/{run['id']}/rerun", {})
    assert again.status_code == 202, again.text
    assert again.json()["rerun_of"] == run["id"]
    assert work(engine, gateway) == "succeeded"
    rerun = lab.analyst.get(f"/api/v1/lab/benchmarks/{again.json()['id']}").json()
    assert rerun["results_digest"] == detail["results_digest"]
    assert len(audit_events(engine, "lab.benchmark_requested")) == 2


def test_benchmark_routes_respect_roles_and_tenants(lab: Lab, engine: Engine) -> None:
    url = f"/api/v1/projects/{lab.project_id}/lab/benchmarks"
    error_of(lab.viewer.post(url, simulated()), 403, "FORBIDDEN")
    error_of(lab.analyst.post(url, simulated()), 403, "FORBIDDEN")
    error_of(lab.outsider.post(url, simulated()), 404, "NOT_FOUND")
    run = lab.engineer.post(url, simulated()).json()
    assert lab.analyst.get(url).json()["total"] == 1
    error_of(lab.viewer.get(url), 403, "FORBIDDEN")
    for path in ("", "/results", "/export"):
        error_of(lab.outsider.get(f"/api/v1/lab/benchmarks/{run['id']}{path}"), 404, "NOT_FOUND")
        error_of(lab.viewer.get(f"/api/v1/lab/benchmarks/{run['id']}{path}"), 403, "FORBIDDEN")
    error_of(lab.outsider.post(f"/api/v1/lab/benchmarks/{run['id']}/rerun", {}), 404, "NOT_FOUND")
    error_of(lab.analyst.post(f"/api/v1/lab/benchmarks/{run['id']}/rerun", {}), 403, "FORBIDDEN")
    # unfinished: nothing to export yet
    error_of(lab.analyst.get(f"/api/v1/lab/benchmarks/{run['id']}/export"), 409, "CONFLICT")


def test_benchmark_requests_are_validated_without_echoing_values(lab: Lab) -> None:
    url = f"/api/v1/projects/{lab.project_id}/lab/benchmarks"
    cases = [
        (simulated(policies=[{"name": "nope"}]), "policies[0].name"),
        (simulated(workload={"name": "nope", "version": 1}), "workload"),
        (simulated(baselines=[{"strategy": "fixed"}]), "baselines[0].alias"),
        (simulated(baselines=[{"strategy": "fixed", "alias": "elsewhere"}]), "baselines[0].alias"),
        (simulated(max_spend_usd="1"), "max_spend_usd"),
        (
            simulated(window={"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}),
            "workload",
        ),
    ]
    for body, field in cases:
        error = error_of(lab.engineer.post(url, body), 400, "INVALID_REQUEST")
        assert field in error["message"]
        assert "nope" not in error["message"]


def test_the_gateway_being_down_is_a_retryable_503(lab: Lab, gateway: FakeLabGateway) -> None:
    gateway.down = True
    error_of(
        lab.engineer.post(f"/api/v1/projects/{lab.project_id}/lab/benchmarks", simulated()),
        503,
        "UNAVAILABLE",
    )


# --- live runs ------------------------------------------------------------------------------


def live(**extra: Any) -> dict[str, Any]:
    return {
        "kind": "live",
        "name": "live check",
        "workload": {"name": "intent-classification", "version": 1},
        "policies": [{"name": "base"}],
        "seed": 3,
        **extra,
    }


def test_a_live_run_needs_the_permission_a_confirmation_and_a_sufficient_limit(
    lab: Lab, engine: Engine, gateway: FakeLabGateway
) -> None:
    url = f"/api/v1/projects/{lab.project_id}/lab/benchmarks"
    error_of(
        lab.engineer.post(url, live(confirm_billable=True, max_spend_usd="1")), 403, "FORBIDDEN"
    )
    error = error_of(lab.admin.post(url, live(max_spend_usd="1")), 400, "INVALID_REQUEST")
    assert "confirm_billable" in error["message"]
    error = error_of(lab.admin.post(url, live(confirm_billable=True)), 400, "INVALID_REQUEST")
    assert "max_spend_usd" in error["message"]
    error = error_of(
        lab.admin.post(url, live(confirm_billable=True, max_spend_usd="0.00000001")),
        400,
        "INVALID_REQUEST",
    )
    assert "upper bound" in error["message"]

    gateway.responder = lambda payload: "billing"
    created = lab.admin.post(url, live(confirm_billable=True, max_spend_usd="1"))
    assert created.status_code == 202, created.text
    assert created.json()["label"] == "live measured"
    assert work(engine, gateway) == "succeeded"

    # only deployments on the Lab list are reached: never the local (ollama) one
    local = str(lab.deployments["local"])
    assert gateway.calls
    assert all(
        target["deployment_id"] != local for call in gateway.calls for target in call["targets"]
    )
    assert {call["purpose"] for call in gateway.calls} == {"benchmark"}
    detail = lab.analyst.get(f"/api/v1/lab/benchmarks/{created.json()['id']}").json()
    assert Decimal(detail["spent_usd"]) == Decimal("0.0001") * len(gateway.calls)
    summary = detail["report"]["policies"][0]["summary"]
    assert summary["quality"]["samples"] == len(gateway.calls)
    assert 0 < summary["quality"]["passed"] < len(gateway.calls)
    results = lab.analyst.get(f"/api/v1/lab/benchmarks/{created.json()['id']}/results").json()
    assert {row["measurement"] for row in results["data"]} == {"measured"}
    assert all(row["request_id"].startswith("req_") for row in results["data"])


def test_a_live_run_stops_at_its_spend_limit(
    lab: Lab, engine: Engine, gateway: FakeLabGateway
) -> None:
    created = lab.admin.post(
        f"/api/v1/projects/{lab.project_id}/lab/benchmarks",
        live(confirm_billable=True, max_spend_usd="1"),
    ).json()
    gateway.cost = Decimal("0.6")  # the provider charged far more than the estimate
    assert work(engine, gateway) == "failed"
    detail = lab.admin.get(f"/api/v1/lab/benchmarks/{created['id']}").json()
    assert detail["error_code"] == "SPEND_LIMIT_REACHED"
    assert len(gateway.calls) == 2


# --- replayed runs --------------------------------------------------------------------------


def record_request(
    engine: Engine,
    lab: Lab,
    *,
    at: datetime,
    selected: str,
    origin: str = "api",
    explicit: str | None = None,
) -> None:
    project_id, org_id = UUID(lab.project_id), UUID(lab.org_id)
    request_id = f"req_{uuid4().hex}"
    features = {
        "input_chars": 120,
        "roles": ["user"],
        "max_tokens": 50,
        "streaming": False,
    }
    if explicit:
        features["explicit_alias"] = explicit
    with Session(engine) as session, session.begin():
        session.add(
            InferenceRequest(
                request_id=request_id,
                org_id=org_id,
                project_id=project_id,
                requested_model="tenax/general",
                task_class="general",
                streamed=False,
                origin=origin,
                status="succeeded",
                attempt_count=1,
                served_alias=selected,
                served_deployment_id=lab.deployments[selected],
                cost_usd=Decimal("0.00002"),
                cost_uncertain=False,
                started_at=at,
                ended_at=at + timedelta(milliseconds=700),
                duration_ms=700,
            )
        )
        session.add(
            RoutingDecision(
                request_id=request_id,
                org_id=org_id,
                project_id=project_id,
                task_class="general",
                strategy="lowest_estimated_cost",
                selected_alias=selected,
                reason="EXPLICIT_ALIAS" if explicit else "LOWEST_ESTIMATED_COST",
                schema_version=3,
                candidate_snapshot={
                    "schema_version": 3,
                    "estimates": {"input_tokens": {"tokens": 30, "source": "x"}},
                    "request": features,
                },
                evaluation_ms=Decimal("0.5"),
                created_at=at,
            )
        )


def test_a_replay_shows_measured_outcomes_where_routes_match(
    lab: Lab, engine: Engine, gateway: FakeLabGateway, clock: FakeClock
) -> None:
    now = clock()
    record_request(engine, lab, at=now - timedelta(hours=2), selected="local")
    record_request(engine, lab, at=now - timedelta(hours=2), selected="quick", explicit="quick")
    record_request(engine, lab, at=now - timedelta(hours=2), selected="quick", origin="lab")
    url = f"/api/v1/projects/{lab.project_id}/lab/benchmarks"
    window = {
        "start": (now - timedelta(days=1)).isoformat(),
        "end": (now - timedelta(minutes=1)).isoformat(),
    }
    body = {
        "kind": "replayed",
        "name": "last day",
        "window": window,
        "policies": [{"name": "base"}],
        "baselines": [{"strategy": "fastest"}],
    }
    created = lab.engineer.post(url, body)
    assert created.status_code == 202, created.text
    assert created.json()["sample_size"] == 1  # the explicit-alias and lab requests left out
    assert work(engine, gateway) == "succeeded"
    detail = lab.analyst.get(f"/api/v1/lab/benchmarks/{created.json()['id']}").json()
    assert detail["label"] == "replayed"
    assert any("named a model alias" in note for note in detail["report"]["caveats"])
    rows = lab.analyst.get(f"/api/v1/lab/benchmarks/{created.json()['id']}/results").json()["data"]
    by_key = {row["policy_key"]: row for row in rows}
    assert (by_key["p1"]["measurement"], by_key["p1"]["latency_ms"]) == ("measured", 700)
    assert (by_key["b1"]["selected_alias"], by_key["b1"]["outcome"]) == ("quick", "unknown")

    empty = dict(
        body,
        window={
            "start": (now - timedelta(days=5)).isoformat(),
            "end": (now - timedelta(days=4)).isoformat(),
        },
    )
    error_of(lab.engineer.post(url, empty), 400, "INVALID_REQUEST")
    future = dict(
        body, window={"start": now.isoformat(), "end": (now + timedelta(hours=1)).isoformat()}
    )
    error_of(lab.engineer.post(url, future), 400, "INVALID_REQUEST")


# --- evaluation sets ------------------------------------------------------------------------


def evaluation_set(name: str = "intents", **extra: Any) -> dict[str, Any]:
    items = [{"input": text, "expected": label} for text, label in LABELS.items()] * 5
    return {
        "name": name,
        "task_class": "classify",
        "scoring_method": "exact_match",
        "synthetic": True,
        "pass_bar": "0.9",
        "min_samples": 20,
        "max_output_tokens": 8,
        "instructions": "Answer with one label.",
        "items": items,
        **extra,
    }


def test_evaluation_sets_are_write_only_and_managed_by_owners_and_admins(lab: Lab) -> None:
    url = f"/api/v1/projects/{lab.project_id}/evaluation-sets"
    for actor in (lab.engineer, lab.analyst, lab.viewer):
        error_of(actor.post(url, evaluation_set()), 403, "FORBIDDEN")
    error_of(lab.outsider.post(url, evaluation_set()), 404, "NOT_FOUND")
    created = lab.admin.post(url, evaluation_set())
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["version"], body["item_count"], body["items_available"]) == (1, 20, True)
    error_of(lab.admin.post(url, evaluation_set()), 409, "CONFLICT")

    detail = lab.analyst.get(f"/api/v1/evaluation-sets/{body['id']}")
    assert detail.status_code == 200
    for text in LABELS:
        assert text not in detail.text
    assert "Answer with one label" not in detail.text
    error_of(lab.viewer.get(f"/api/v1/evaluation-sets/{body['id']}"), 403, "FORBIDDEN")
    error_of(lab.outsider.get(f"/api/v1/evaluation-sets/{body['id']}"), 404, "NOT_FOUND")
    assert lab.analyst.get(url).json()["total"] == 1

    bad = evaluation_set("other", items=[{"input": "x", "expected": {"a": 1}}])
    error = error_of(lab.admin.post(url, bad), 400, "INVALID_REQUEST")
    assert "items[0].expected" in error["message"]
    error = error_of(
        lab.admin.post(url, evaluation_set("third", task_class="code")), 400, "INVALID_REQUEST"
    )
    assert "task_class" in error["message"]

    versioned = lab.admin.put(
        f"/api/v1/evaluation-sets/{body['id']}/items",
        {"items": [{"input": "Where is your office?", "expected": "other"}]},
    ).json()
    assert (versioned["version"], versioned["item_count"]) == (2, 1)
    assert versioned["content_digest"] != body["content_digest"]
    error_of(lab.engineer.delete(f"/api/v1/evaluation-sets/{body['id']}/items"), 403, "FORBIDDEN")
    purged = lab.admin.delete(f"/api/v1/evaluation-sets/{body['id']}/items").json()
    assert purged["items_available"] is False
    assert purged["items_purged_at"] is not None


def run_body(lab: Lab, *aliases: str, **extra: Any) -> dict[str, Any]:
    return {
        "deployment_ids": [str(lab.deployments[alias]) for alias in aliases],
        "confirm_billable": True,
        "max_spend_usd": "1",
        **extra,
    }


def gated_decision(engine: Engine, lab: Lab) -> Any:
    snapshot = RoutingSnapshotDocument.model_validate(
        db_snapshot(engine, UUID(lab.project_id), ["classify"])
    )
    policy = parse_policy(
        policy_document(
            "gated",
            ["cheap", "quick"],
            gates=[
                {
                    "task_class": "classify",
                    "evaluation_set": "intents",
                    "min_pass_rate": "0.9",
                    "min_samples": 20,
                }
            ],
        )
    )[0]
    assert policy is not None
    features = {
        "task_class": "classify",
        "input_chars": 40,
        "roles": ["user"],
        "max_tokens": 8,
        "streaming": False,
    }
    return decide(snapshot.inputs(routing_request(features, now=snapshot.captured_at), policy))


def test_an_evaluation_run_records_results_that_change_what_a_gate_admits(
    lab: Lab, engine: Engine, gateway: FakeLabGateway
) -> None:
    created = lab.admin.post(
        f"/api/v1/projects/{lab.project_id}/evaluation-sets", evaluation_set()
    ).json()
    before = gated_decision(engine, lab)
    assert before.selected is None  # no evidence yet: the gate admits nobody

    def responder(payload: Any) -> str:
        text = payload["messages"][-1]["content"]
        assert payload["messages"][0] == {"role": "system", "content": "Answer with one label."}
        right = LABELS[text]
        return right if payload["targets"][0]["alias"] == "quick" else "other"

    gateway.responder = responder
    url = f"/api/v1/evaluation-sets/{created['id']}/runs"
    run = lab.admin.post(url, run_body(lab, "quick", "cheap"))
    assert run.status_code == 202, run.text
    assert run.json()["label"] == "live measured"
    assert work(engine, gateway) == "succeeded"
    assert len(gateway.calls) == 40
    assert {call["purpose"] for call in gateway.calls} == {"evaluation"}

    finished = lab.analyst.get(f"/api/v1/evaluation-runs/{run.json()['id']}").json()
    summary = {entry["alias"]: entry for entry in finished["summary"]}
    assert (summary["quick"]["pass_rate"], summary["quick"]["passed"]) == ("1.00000", True)
    assert (summary["cheap"]["pass_rate"], summary["cheap"]["passed"]) == ("0.25000", False)
    with Session(engine) as session:
        results = session.scalars(select(QualityGateResult)).all()
        assert {r.source for r in results} == {"lab"}
        assert all(r.run_id == UUID(run.json()["id"]) for r in results)
    assert len(audit_events(engine, "lab.quality_result_recorded")) == 2
    assert "My card" not in json.dumps(
        [e.event_metadata for e in audit_events(engine, "lab.quality_result_recorded")]
    )

    after = gated_decision(engine, lab)
    assert after.selected == "quick"
    cheap = after.candidate("cheap")
    assert cheap is not None
    assert "QUALITY_GATE_FAILED" in cheap.reasons

    items = lab.analyst.get(f"/api/v1/evaluation-runs/{run.json()['id']}/items?limit=100").json()
    assert items["total"] == 40
    assert {item["outcome"] for item in items["data"]} == {"pass", "fail"}
    assert "content" not in items["data"][0]
    detail = lab.analyst.get(f"/api/v1/evaluation-sets/{created['id']}").json()
    assert {r["deployment_name"] for r in detail["results"]} == {"quick", "cheap"}


def test_a_live_comparison_leaves_out_cases_the_evidence_was_measured_on(
    lab: Lab, engine: Engine, gateway: FakeLabGateway
) -> None:
    """The leak check opens the sealed items, and reports a count and nothing else."""
    project = f"/api/v1/projects/{lab.project_id}"
    workload = workloads.find("intent-classification", 1)
    assert workload is not None
    leaked = workload.cases[0].messages[-1].content
    items = [{"input": text, "expected": label} for text, label in LABELS.items()] * 5
    items[0] = {"input": f"  {leaked.upper()} ", "expected": "billing"}
    created = lab.admin.post(f"{project}/evaluation-sets", evaluation_set(items=items)).json()
    gate = {
        "task_class": "classify",
        "evaluation_set": "intents",
        "min_pass_rate": "0.9",
        "min_samples": 20,
    }
    gateway.responder = lambda payload: next(
        (item["expected"] for item in items if item["input"] == payload["messages"][-1]["content"]),
        "other",
    )
    lab.admin.post(f"/api/v1/evaluation-sets/{created['id']}/runs", run_body(lab, "quick"))
    assert work(engine, gateway) == "succeeded"
    publish(
        engine, UUID(lab.project_id), policy_document("gated", ["cheap", "quick"], gates=[gate])
    )

    def compared() -> Any:
        body = live(
            confirm_billable=True,
            max_spend_usd="1",
            policies=[{"name": "base"}, {"name": "gated"}],
        )
        run = lab.admin.post(f"{project}/lab/benchmarks", body)
        assert run.status_code == 202, run.text
        assert work(engine, gateway) == "succeeded"
        return lab.analyst.get(f"/api/v1/lab/benchmarks/{run.json()['id']}")

    response = compared()
    comparison = response.json()["report"]["comparison"]
    assert comparison["held_out"] == {
        "status": "held_out",
        "overlapping_cases_left_out": 1,
        "evaluation_items_compared": 20,
        "evaluation_sets_checked": ["intents"],
        "evaluation_sets_unchecked": {},
    }
    cases = len(workload.cases)
    assert comparison["policies"][0]["quality"]["cases"] == cases - 1
    assert comparison["policies"][0]["success"]["cases"] == cases
    assert [entry["alias"] for entry in comparison["calibration"]] == ["quick"]
    assert leaked.lower() not in response.text.lower()

    # With the items purged nobody can tell any more, and the report says so.
    lab.admin.delete(f"/api/v1/evaluation-sets/{created['id']}/items")
    comparison = compared().json()["report"]["comparison"]
    assert comparison["held_out"]["status"] == "unverified"
    assert comparison["held_out"]["evaluation_sets_unchecked"] == {"intents": "ITEMS_UNAVAILABLE"}
    assert comparison["policies"][0]["improvement_shown"] is False


def test_evaluation_runs_are_guarded(lab: Lab, engine: Engine, gateway: FakeLabGateway) -> None:
    created = lab.admin.post(
        f"/api/v1/projects/{lab.project_id}/evaluation-sets", evaluation_set()
    ).json()
    url = f"/api/v1/evaluation-sets/{created['id']}/runs"
    error_of(lab.engineer.post(url, run_body(lab, "quick")), 403, "FORBIDDEN")
    error_of(lab.outsider.post(url, run_body(lab, "quick")), 404, "NOT_FOUND")
    error = error_of(
        lab.admin.post(url, run_body(lab, "quick", confirm_billable=False)), 400, "INVALID_REQUEST"
    )
    assert "confirm_billable" in error["message"]
    error = error_of(lab.admin.post(url, run_body(lab, "local")), 400, "INVALID_REQUEST")
    assert "Lab list" in error["message"]
    error = error_of(
        lab.admin.post(url, run_body(lab, "quick", max_spend_usd="0.00000001")),
        400,
        "INVALID_REQUEST",
    )
    assert "upper bound" in error["message"]
    error = error_of(
        lab.admin.post(url, {**run_body(lab, "quick"), "deployment_ids": [str(uuid4())]}),
        400,
        "INVALID_REQUEST",
    )
    assert "deployment_ids[0]" in error["message"]

    queued = lab.admin.post(url, run_body(lab, "quick")).json()
    error_of(lab.admin.post(url, run_body(lab, "quick")), 409, "CONFLICT")
    error_of(lab.admin.delete(f"/api/v1/evaluation-sets/{created['id']}/items"), 409, "CONFLICT")
    error_of(lab.outsider.get(f"/api/v1/evaluation-runs/{queued['id']}"), 404, "NOT_FOUND")
    error_of(lab.viewer.get(f"/api/v1/evaluation-runs/{queued['id']}"), 403, "FORBIDDEN")

    gateway.refuse = "NOT_ELIGIBLE"
    assert work(engine, gateway) == "failed"
    failed = lab.admin.get(f"/api/v1/evaluation-runs/{queued['id']}").json()
    assert failed["error_code"] == "NOT_ELIGIBLE"
    with Session(engine) as session:
        assert session.scalars(select(QualityGateResult)).all() == []

    lab.admin.delete(f"/api/v1/evaluation-sets/{created['id']}/items")
    error_of(lab.admin.post(url, run_body(lab, "quick")), 409, "CONFLICT")


# --- the playground -------------------------------------------------------------------------


def test_the_playground_routes_calls_and_shows_the_answer_once(
    lab: Lab, engine: Engine, gateway: FakeLabGateway
) -> None:
    url = f"/api/v1/projects/{lab.project_id}/lab/playground"
    body = {
        "task_class": "general",
        "policy": "base",
        "messages": [{"role": "user", "content": "Say hello."}],
        "max_tokens": 20,
    }
    gateway.responder = lambda payload: "Hello there."
    answer = lab.engineer.post(url, body)
    assert answer.status_code == 200, answer.text
    result = answer.json()
    assert result["label"] == "live measured"
    assert result["content"] == "Hello there."
    assert result["decision"]["selected_deployment"] == "cheap"
    assert "local" not in result["considered"]
    assert result["outcome"]["status"] == "succeeded"
    events = audit_events(engine, "lab.playground_called")
    assert len(events) == 1
    assert "Hello" not in json.dumps(events[0].event_metadata)

    fixed = lab.engineer.post(url, {**body, "alias": "quick"}).json()
    assert fixed["decision"]["selected_deployment"] == "quick"
    assert fixed["policy"]["policy_version_id"] is None
    error = error_of(lab.engineer.post(url, {**body, "alias": "nope"}), 400, "INVALID_REQUEST")
    assert "alias" in error["message"]
    error_of(lab.analyst.post(url, body), 403, "FORBIDDEN")
    error_of(lab.viewer.post(url, body), 403, "FORBIDDEN")
    error_of(lab.outsider.post(url, body), 404, "NOT_FOUND")


# --- the worker -----------------------------------------------------------------------------


def test_a_run_whose_heartbeat_stopped_is_declared_lost(lab: Lab, engine: Engine) -> None:
    run = lab.engineer.post(f"/api/v1/projects/{lab.project_id}/lab/benchmarks", simulated()).json()
    now = datetime.now(UTC)
    assert runs.claim(engine, now - timedelta(minutes=10)) is not None
    assert runs.sweep_lost(engine, now, timedelta(minutes=2)) == 1
    with Session(engine) as session:
        row = session.get(BenchmarkRun, UUID(run["id"]))
        assert row is not None
        assert (row.status, row.error_code) == ("failed", "WORKER_LOST")
    assert runs.claim(engine, now) is None


def test_runs_are_claimed_oldest_first_and_fail_cleanly(
    lab: Lab, engine: Engine, gateway: FakeLabGateway, clock: FakeClock
) -> None:
    created = lab.admin.post(
        f"/api/v1/projects/{lab.project_id}/evaluation-sets", evaluation_set()
    ).json()
    evaluation = lab.admin.post(
        f"/api/v1/evaluation-sets/{created['id']}/runs", run_body(lab, "quick")
    ).json()
    clock.advance(seconds=1)
    benchmark = lab.engineer.post(
        f"/api/v1/projects/{lab.project_id}/lab/benchmarks", simulated()
    ).json()
    assert work(engine, gateway, opener=None) == "failed"  # the evaluation came first
    with Session(engine) as session:
        row = session.get(EvaluationRun, UUID(evaluation["id"]))
        assert row is not None
        assert row.error_code == "LAB_DATA_KEYS_MISSING"
    gateway.down = True
    assert work(engine, gateway) == "succeeded"  # a simulation needs no gateway
    assert lab.engineer.get(f"/api/v1/lab/benchmarks/{benchmark['id']}").json()["status"] == (
        "succeeded"
    )


def test_the_worker_loop_runs_one_run_per_turn_and_keeps_a_heartbeat(
    lab: Lab, engine: Engine, gateway: FakeLabGateway, tmp_path: Any
) -> None:
    from app.lab import worker

    beat = tmp_path / "heartbeat"
    assert not worker.heartbeat_is_fresh(beat)
    worker.touch(beat)
    assert worker.heartbeat_is_fresh(beat)

    context = WorkerContext(
        engine=engine,
        gateway=gateway,
        opener=OPENER,
        clock=lambda: datetime.now(UTC),
        heartbeat=lambda: worker.touch(beat),
    )
    assert worker.run_once(engine, context, timedelta(minutes=2)) is False
    lab.engineer.post(f"/api/v1/projects/{lab.project_id}/lab/benchmarks", simulated())
    assert worker.run_once(engine, context, timedelta(minutes=2)) is True
    assert worker.run_once(engine, context, timedelta(minutes=2)) is False
