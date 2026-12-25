"""Tenax Lab's pure parts: workloads, scoring, simulation, replay, reports, the client."""

import csv
import io
import json
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx2
import pytest
from adaptive_router.snapshots import RoutingSnapshotDocument
from adaptive_router.validation import parse_policy

from app.lab import workloads
from app.lab.benchmarks import (
    Compared,
    baseline,
    live_plan,
    published,
    replay,
    simulate,
)
from app.lab.gateway import HttpLabGateway, LabGatewayUnavailable, parse_execute
from app.lab.report import (
    build_report,
    export_csv,
    nearest_rank,
    policy_summary,
    results_digest,
)
from app.lab.scoring import ExpectedAnswerError, check_expected, score
from tests.lab_support import CAPTURED_AT, policy_document


def entry(alias: str, *, price: str, ttfb: int, reliability: float | None) -> dict[str, Any]:
    return {
        "alias": alias,
        "provider": "mock",
        "capabilities": {"chat": True, "streaming": True, "system_messages": True},
        "rate_card": {
            "currency": "USD",
            "input_per_million": price,
            "output_per_million": price,
            "source": "admin_declared",
            "verified": False,
            "rate_card_id": f"rc-{alias}",
        },
        "latency": {
            "ttfb_ms": ttfb,
            "ms_per_output_token": "10",
            "source": "admin_declared",
            "verified": False,
        },
        "reliability": reliability,
        "deployment_id": str(uuid5(NAMESPACE_URL, alias)),
        "deployment_name": alias,
        "host": "mock-llm",
    }


def snapshot() -> RoutingSnapshotDocument:
    evidence: dict[str, list[Any]] = {"evaluation_sets": [], "quality_results": []}
    return RoutingSnapshotDocument.model_validate(
        {
            "captured_at": CAPTURED_AT.isoformat(),
            "deployments": [
                entry("cheap", price="0.10", ttfb=900, reliability=0.7),
                entry("quick", price="1.00", ttfb=200, reliability=0.99),
            ],
            "evidence": {
                "classify": evidence,
                "general": evidence,
                "summarize": evidence,
                "extract": evidence,
            },
        }
    )


def policies() -> list[tuple[str, Any]]:
    cheapest = parse_policy(policy_document("cheapest", ["cheap", "quick"]))[0]
    fastest = parse_policy(
        policy_document("fastest", ["cheap", "quick"], strategy="lowest_predicted_latency")
    )[0]
    assert cheapest is not None
    assert fastest is not None
    return [("p1", cheapest), ("p2", fastest)]


def samples(repetitions: int = 2) -> list[workloads.Sample]:
    workload = workloads.find("support-mix", 1)
    assert workload is not None
    return workloads.expand(workloads.workload_cases(workload), repetitions)


# --- workloads ------------------------------------------------------------------------------


def test_the_fixture_workloads_load_are_synthetic_and_have_stable_digests() -> None:
    catalog = workloads.catalog()
    assert set(catalog) == {
        ("support-mix", 1),
        ("intent-classification", 1),
        ("intent-held-out", 1),
    }
    for workload in catalog.values():
        assert workload.synthetic
        assert len(workload.digest()) == 64
        assert workload.digest() == workload.model_copy().digest()


def test_samples_carry_features_only_in_a_fixed_order() -> None:
    expanded = samples(2)
    workload = workloads.find("support-mix", 1)
    assert workload is not None
    assert len(expanded) == 2 * workload.samples_per_repetition()
    assert [s.index for s in expanded] == list(range(len(expanded)))
    first = expanded[0]
    assert set(first.features) == {
        "case_id",
        "task_class",
        "input_chars",
        "roles",
        "max_tokens",
        "streaming",
    }
    assert "messages" not in json.dumps([s.features for s in expanded])


# --- scoring --------------------------------------------------------------------------------


def test_exact_match_ignores_case_spacing_quotes_and_a_full_stop() -> None:
    assert score("exact_match", "billing", ' "Billing." ')
    assert not score("exact_match", "billing", "account")
    assert not score("exact_match", "billing", None)


def test_field_match_and_schema_validity_read_json_even_in_a_fence() -> None:
    answer = '```json\n{"order_id": "48213", "city": "Leeds", "n": 2}\n```'
    assert score("field_match", {"city": "Leeds"}, answer)
    assert not score("field_match", {"city": "London"}, answer)
    assert score("schema_validity", {"required": ["order_id"], "types": {"n": "integer"}}, answer)
    assert not score("schema_validity", {"types": {"n": "string"}}, answer)
    assert not score("field_match", {"city": "Leeds"}, "not json")


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("exact_match", {"a": 1}),
        ("exact_match", "  "),
        ("field_match", "x"),
        ("schema_validity", {"required": "x"}),
        ("schema_validity", {"types": {"a": "date"}}),
        ("schema_validity", {"other": 1}),
        ("regex", "x"),
    ],
)
def test_expected_answers_must_fit_their_method(method: str, expected: Any) -> None:
    with pytest.raises(ExpectedAnswerError):
        check_expected(method, expected)


# --- simulation -----------------------------------------------------------------------------


def test_a_simulation_is_reproducible_from_its_seed() -> None:
    first = simulate(snapshot(), policies(), samples(), seed=42)
    again = simulate(snapshot(), policies(), samples(), seed=42)
    other = simulate(snapshot(), policies(), samples(), seed=43)
    assert results_digest(first) == results_digest(again)
    assert results_digest(first) != results_digest(other)
    assert {row["measurement"] for row in first} == {"simulated"}


def test_policies_see_the_same_draw_on_the_same_deployment() -> None:
    """Common random numbers: a sample sent to one deployment fares the same under any
    policy, so differences come from routing alone."""
    snap = snapshot()
    rows = simulate(snap, [policies()[0], ("p3", policies()[0][1])], samples(), seed=7)
    by_key: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_key.setdefault(row["policy_key"], []).append(row)
    strip = [{k: v for k, v in r.items() if k != "policy_key"} for r in by_key["p1"]]
    assert strip == [{k: v for k, v in r.items() if k != "policy_key"} for r in by_key["p3"]]


def test_simulation_falls_back_and_charges_only_the_served_attempt() -> None:
    rows = simulate(snapshot(), policies()[:1], samples(10), seed=1)
    fallbacks = [row for row in rows if row["fallback"]]
    assert fallbacks, "cheap (reliability 0.7) fails often enough to fall back"
    for row in fallbacks:
        if row["outcome"] == "succeeded":
            assert row["served_alias"] == "quick"
            assert row["attempts"] == 2
    assert all(row["cost_usd"] is None for row in rows if row["outcome"] == "failed")


def test_a_baseline_keeps_the_reference_constraints() -> None:
    gate = {
        "task_class": "classify",
        "evaluation_set": "s",
        "min_pass_rate": "0.9",
        "min_samples": 1,
    }
    reference = published(
        "p1", "ref", 1, str(uuid4()), policy_document("ref", ["cheap", "quick"], gates=[gate])
    )
    document = baseline("b1", reference, "fixed", "quick")
    assert document["constraints"] == reference.document["constraints"]
    assert document["routing"]["fixed_alias"] == "quick"
    assert document["routing"]["allowed_model_aliases"] == ["cheap", "quick"]
    assert parse_policy(document)[0] is not None


# --- replay ---------------------------------------------------------------------------------


def test_replay_shows_recorded_outcomes_only_where_the_route_matches() -> None:
    recorded = {
        "request_id": f"req_{uuid4().hex}",
        "selected_alias": "cheap",
        "served_alias": "cheap",
        "status": "succeeded",
        "attempts": 1,
        "duration_ms": 812,
        "first_byte_ms": 600,
        "cost_usd": "0.00000300",
        "cost_uncertain": False,
    }
    case = {
        "case_id": "req_1",
        "task_class": "general",
        "input_chars": 40,
        "roles": ["user"],
        "max_tokens": None,
        "streaming": False,
        "count": 1,
        "recorded": recorded,
    }
    rows = replay(snapshot(), policies(), workloads.expand([case], 1))
    cheapest, fastest = rows
    assert cheapest["measurement"] == "measured"
    assert (cheapest["latency_ms"], cheapest["ttfb_ms"]) == (812, 600)
    assert cheapest["cost_usd"] == Decimal("0.00000300")
    assert fastest["selected_alias"] == "quick"
    assert (fastest["measurement"], fastest["outcome"]) == ("estimated", "unknown")
    assert fastest["request_id"] == recorded["request_id"]


# --- live plan ------------------------------------------------------------------------------


def test_a_live_plan_only_reaches_allowed_deployments_and_bounds_each_call() -> None:
    snap = snapshot()
    cheap_id = snap.deployments[0].deployment_id
    assert cheap_id is not None
    calls = list(live_plan(snap, policies(), samples(1), frozenset({cheap_id}), 7))
    assert calls
    for call in calls:
        assert [alias for alias, _ in call.targets] == ["cheap"]
        assert call.bound_usd > 0


def test_a_live_plan_interleaves_policies_sample_by_sample_in_a_seeded_order() -> None:
    snap = snapshot()
    allowed = frozenset(d.deployment_id for d in snap.deployments if d.deployment_id)
    compared = policies()
    work = samples(2)

    def order(seed: int) -> list[tuple[int, str]]:
        return [(c.sample.index, c.key) for c in live_plan(snap, compared, work, allowed, seed)]

    first = order(7)
    # every policy's call for one sample comes before the next sample's
    assert [index for index, _ in first] == sorted(index for index, _ in first)
    assert len(first) == len(work) * len(compared)
    # the order within a sample comes from the seed, and the same seed repeats it
    assert order(7) == first
    orders = {tuple(order(seed)) for seed in range(12)}
    assert len(orders) > 1


# --- reports --------------------------------------------------------------------------------


def test_nearest_rank_is_exact() -> None:
    assert nearest_rank([5, 1, 3, 2, 4], 0.5) == 3
    assert nearest_rank(list(range(1, 101)), 0.95) == 95
    assert nearest_rank([], 0.5) is None


def test_a_summary_splits_spend_and_counts_refusals_against_a_policy() -> None:
    rows: list[dict[str, Any]] = [
        {
            "outcome": "succeeded",
            "cost_usd": "0.10",
            "cost_uncertain": False,
            "latency_ms": 10,
            "ttfb_ms": None,
            "attempts": 1,
            "fallback": False,
            "selected_alias": "a",
            "served_alias": "a",
            "measurement": "measured",
            "error_code": None,
            "quality_pass": True,
        },
        {
            "outcome": "succeeded",
            "cost_usd": "0.20",
            "cost_uncertain": True,
            "latency_ms": 30,
            "ttfb_ms": None,
            "attempts": 2,
            "fallback": True,
            "selected_alias": "a",
            "served_alias": "b",
            "measurement": "measured",
            "error_code": None,
            "quality_pass": False,
        },
        {
            "outcome": "rejected",
            "cost_usd": None,
            "cost_uncertain": False,
            "latency_ms": None,
            "ttfb_ms": None,
            "attempts": 0,
            "fallback": False,
            "selected_alias": None,
            "served_alias": None,
            "measurement": "measured",
            "error_code": "NOT_ELIGIBLE",
            "quality_pass": None,
        },
    ]
    summary = policy_summary(rows)
    assert summary["success_rate"] == "0.6667"
    assert summary["cost"] == {
        "calculated_usd": "0.1",
        "upper_bound_usd": "0.2",
        "uncertain": True,
        "samples": 2,
        "mean_per_success_usd": "0.15",
    }
    assert summary["latency_ms"] == {"p50": 10, "p95": 30, "samples": 2}
    assert summary["fallback_rate"] == "0.5000"
    assert summary["quality"] == {"samples": 2, "passed": 1, "pass_rate": "0.5000"}
    assert summary["errors"] == {"NOT_ELIGIBLE": 1}
    assert summary["repetitions"] is None  # one repetition: nothing to spread


def test_a_summary_reports_each_repetition_and_the_spread_between_them() -> None:
    def row(repetition: int, outcome: str, latency: int | None) -> dict[str, Any]:
        return {
            "repetition": repetition,
            "outcome": outcome,
            "cost_usd": None,
            "cost_uncertain": False,
            "latency_ms": latency,
            "ttfb_ms": None,
            "attempts": 1,
            "fallback": False,
            "selected_alias": "a",
            "served_alias": "a",
            "measurement": "simulated",
            "error_code": None,
            "quality_pass": None,
        }

    rows = [
        row(1, "succeeded", 10),
        row(1, "succeeded", 20),
        row(2, "succeeded", 40),
        row(2, "failed", None),
    ]
    spread = policy_summary(rows)["repetitions"]
    assert [r["latency_ms"]["p50"] for r in spread["runs"]] == [10, 40]
    assert [r["success_rate"] for r in spread["runs"]] == ["1.0000", "0.5000"]
    assert spread["spread"] == {
        "success_rate": {"min": "0.5000", "max": "1.0000"},
        "p50_ms": {"min": "10", "max": "40"},
        "p95_ms": {"min": "20", "max": "40"},
    }


def test_a_report_records_its_inputs_and_labels() -> None:
    snap = snapshot()
    rows = simulate(snap, policies(), samples(1), seed=5)
    compared = [
        Compared(
            "p1",
            "cheapest v1",
            "published",
            "cheapest",
            1,
            None,
            "h1",
            policy_document("cheapest", ["cheap", "quick"]),
        ),
        Compared(
            "p2",
            "fastest v1",
            "published",
            "fastest",
            1,
            None,
            "h2",
            policy_document("fastest", ["cheap", "quick"]),
        ),
    ]
    report = build_report(
        run={
            "kind": "simulated",
            "name": "t",
            "seed": 5,
            "repetitions": 1,
            "workload": {"name": "support-mix", "version": 1},
        },
        snapshot=snap,
        policies=compared,
        rows=rows,
        synthetic=True,
    )
    assert report["label"] == "simulated"
    assert report["sample_size"] == len(samples(1))
    assert report["snapshot"]["digest"] == snap.digest()
    assert report["cost_estimator"]["rate_card_ids"] == ["rc-cheap", "rc-quick"]
    assert any("not measurements" in note for note in report["caveats"])
    assert any("synthetic" in note for note in report["caveats"])
    assert report["policies"][0]["summary"]["samples"] == len(samples(1))


def test_the_csv_export_labels_every_row_and_defuses_formulas() -> None:
    rows: list[dict[str, Any]] = [
        {
            "policy_key": "p1",
            "sample": 0,
            "case_id": "=cmd()",
            "repetition": 0,
            "task_class": "general",
            "selected_alias": "a",
            "selection_reason": "X",
            "outcome": "succeeded",
            "error_code": None,
            "served_alias": "a",
            "served_deployment_id": None,
            "attempts": 1,
            "fallback": False,
            "latency_ms": 5,
            "ttfb_ms": None,
            "cost_usd": Decimal("0.1"),
            "cost_uncertain": False,
            "quality_pass": None,
            "measurement": "measured",
            "request_id": None,
        },
    ]
    parsed = list(csv.reader(io.StringIO(export_csv("live", rows))))
    assert parsed[0][0] == "run_label"
    assert parsed[1][0] == "live measured"
    assert parsed[1][3] == "'=cmd()"


# --- the gateway client ---------------------------------------------------------------------


def test_an_execute_answer_is_checked_field_by_field() -> None:
    answer = parse_execute(
        {
            "status": "failed",
            "code": "not a code <script>",
            "reasons": {"Bad Alias!": ["X"], "ok": ["GOOD", "bad code"]},
            "served_alias": "../etc",
            "attempts": True,
            "cost_usd": "-1",
            "content": 5,
        }
    )
    assert answer.code == "UPSTREAM_ERROR"
    assert answer.reasons == {"ok": ["GOOD"]}
    assert answer.served_alias is None
    assert (answer.attempts, answer.cost_usd, answer.content) == (0, None, None)
    with pytest.raises(LabGatewayUnavailable):
        parse_execute({"status": "maybe"})


def test_the_client_sends_the_token_follows_no_redirect_and_reads_the_snapshot() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path.endswith("/snapshot"):
            return httpx2.Response(
                200,
                json={
                    "found": True,
                    "snapshot": {"x": 1},
                    "live_allowed_deployment_ids": [str(uuid4()), "nope"],
                },
            )
        return httpx2.Response(307, headers={"location": "http://elsewhere/"})

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    gateway = HttpLabGateway("http://gateway:8080/", "t" * 40, client=client)
    answer = gateway.snapshot(org_id=uuid4(), project_id=uuid4(), task_classes=["general"])
    assert answer.found
    assert len(answer.live_allowed) == 1
    assert seen[0].headers["authorization"] == "Bearer " + "t" * 40
    with pytest.raises(LabGatewayUnavailable):
        gateway.execute({})
    assert len(seen) == 2
