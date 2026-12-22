"""Comparing policies on the same cases, with uncertainty and held-out checks (ADR 0049)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from adaptive_router.snapshots import RoutingSnapshotDocument

from app.lab.benchmarks import Compared, published
from app.lab.comparison import HeldOutCheck, compare, normalized
from tests.lab_support import policy_document

CHEAP = "00000000-0000-0000-0000-00000000000a"
GOOD = "00000000-0000-0000-0000-00000000000b"
GATE = {
    "task_class": "classify",
    "evaluation_set": "intents",
    "min_pass_rate": "0.9",
    "min_samples": 20,
}
CHECKED = HeldOutCheck(items=20, checked=frozenset({"intents"}))


def compared(key: str, name: str, *, gates: list[dict[str, Any]] | None = None) -> Compared:
    return published(key, name, 1, "v", policy_document(name, ["cheap", "good"], gates=gates))


REFERENCE = compared("p1", "cheapest")
GATED = compared("p2", "gated", gates=[GATE])


def snapshot(*, good_rate: str = "1", version: int = 1) -> RoutingSnapshotDocument:
    def deployment(alias: str, deployment_id: str) -> dict[str, Any]:
        capabilities = {"chat": True, "system_messages": True}
        return {
            "alias": alias,
            "provider": "mock",
            "capabilities": capabilities,
            "deployment_id": deployment_id,
        }

    def result(deployment_id: str, rate: str) -> dict[str, Any]:
        return {
            "evaluation_set": "intents",
            "evaluation_set_version": version,
            "deployment_id": deployment_id,
            "capability_version": 1,
            "sample_count": 40,
            "pass_rate": rate,
            "evaluated_at": "2026-12-01T00:00:00Z",
        }

    return RoutingSnapshotDocument.model_validate(
        {
            "captured_at": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
            "deployments": [deployment("cheap", CHEAP), deployment("good", GOOD)],
            "evidence": {
                "classify": {
                    "evaluation_sets": [
                        {
                            "name": "intents",
                            "version": 1,
                            "task_class": "classify",
                            "scoring_method": "exact_match",
                        }
                    ],
                    "quality_results": [result(CHEAP, "0.7"), result(GOOD, good_rate)],
                }
            },
        }
    )


def row(key: str, case: int, correct: bool | None, **values: Any) -> dict[str, Any]:
    cheap = key == "p1"
    return {
        "policy_key": key,
        "sample": case,
        "case_id": f"case-{case:03d}",
        "task_class": "classify",
        "outcome": "succeeded",
        "error_code": None,
        "served_alias": "cheap" if cheap else "good",
        "served_deployment_id": CHEAP if cheap else GOOD,
        "latency_ms": 100 + case % 7 + (0 if cheap else 25),
        "cost_usd": "0.0001" if cheap else "0.0004",
        "cost_uncertain": False,
        "quality_pass": correct,
        "measurement": "measured",
        **values,
    }


def rows(first: list[bool], second: list[bool]) -> list[dict[str, Any]]:
    return [row("p1", i, ok) for i, ok in enumerate(first)] + [
        row("p2", i, ok) for i, ok in enumerate(second)
    ]


def ids(count: int) -> frozenset[str]:
    return frozenset(f"case-{i:03d}" for i in range(count))


def run(data: list[dict[str, Any]], count: int, **changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "policies": [REFERENCE, GATED],
        "rows": data,
        "snapshot": snapshot(),
        "labelled": ids(count),
        "check": CHECKED,
        **changes,
    }
    return compare(**arguments)


# 60 cases: the reference is right on 40, the policy on 54, and two are only the reference's.
FIRST = [True] * 40 + [False] * 20
SECOND = [True] * 38 + [False] * 2 + [True] * 16 + [False] * 4


def test_an_improvement_is_shown_with_its_interval_and_test() -> None:
    result = run(rows(FIRST, SECOND), 60)

    assert result["reference"] == "p1"
    assert result["held_out"]["status"] == "held_out"
    (policy,) = result["policies"]
    quality = policy["quality"]
    assert (quality["cases"], quality["only_reference"], quality["only_policy"]) == (60, 2, 16)
    assert quality["difference"] == pytest.approx(14 / 60, abs=1e-6)
    assert 0 < quality["interval"]["lower"] < 14 / 60 < quality["interval"]["upper"]
    assert quality["p_value"] == pytest.approx(0.001312, abs=1e-6)
    assert quality["finding"] == "higher"
    assert policy["improvement_shown"] is True
    assert policy["constraints"] == {"kept": True, "loosened": []}
    assert policy["latency"]["median_difference_ms"] == 25
    assert policy["cost"]["median_difference_usd"] == "0.0003"
    assert policy["cost"]["total_difference_usd"] == "0.018"


def test_what_the_average_hides_is_listed() -> None:
    data = rows(FIRST, SECOND)
    data[60 + 38] = row("p2", 38, None, outcome="rejected", error_code="NO_ELIGIBLE_DEPLOYMENT")
    data[60 + 39] = row("p2", 39, False, outcome="failed", error_code="UPSTREAM_ERROR")

    failures = run(data, 60)["policies"][0]["failures"]

    assert failures["regression_count"] == 2
    assert [(f["case_id"], f["how"], f["error_code"]) for f in failures["regressions"]] == [
        ("case-038", "refused", "NO_ELIGIBLE_DEPLOYMENT"),
        ("case-039", "call_failed", "UPSTREAM_ERROR"),
    ]
    assert failures["improvement_count"] == 16
    assert failures["how"] == {"wrong_answer": 4, "call_failed": 1, "refused": 1}
    assert failures["by_task_class"] == [
        {"task_class": "classify", "cases": 60, "reference_correct": 40, "policy_correct": 54}
    ]


def test_a_refusal_is_not_a_way_to_improve() -> None:
    """Answering only what it gets right does not raise a policy's rate."""
    data = [row("p1", i, i < 30) for i in range(40)]
    data += [row("p2", i, True) for i in range(30)]
    data += [row("p2", i, None, outcome="rejected") for i in range(30, 40)]

    quality = run(data, 40)["policies"][0]["quality"]

    assert (quality["cases"], quality["difference"], quality["finding"]) == (40, 0, "not_shown")


def test_a_small_difference_is_not_called_one() -> None:
    result = run(rows([True] * 8 + [False] * 2, [True] * 10), 10)

    quality = result["policies"][0]["quality"]
    assert quality["difference"] == pytest.approx(0.2)
    assert quality["finding"] == "not_shown"
    assert result["policies"][0]["improvement_shown"] is False


def test_repeating_a_case_adds_no_evidence() -> None:
    once = run(rows(FIRST, SECOND), 60)
    repeated = rows(FIRST, SECOND)
    for copy in range(1, 5):
        repeated += [{**r, "sample": r["sample"] + 60 * copy} for r in rows(FIRST, SECOND)]

    assert run(repeated, 60)["policies"] == once["policies"]


def test_cases_that_repeat_an_evaluation_item_are_left_out_and_not_named() -> None:
    leaked = HeldOutCheck(
        items=20,
        checked=frozenset({"intents"}),
        overlapping=frozenset(f"case-{i:03d}" for i in range(40, 56)),
    )

    result = run(rows(FIRST, SECOND), 60, check=leaked)

    assert result["held_out"]["overlapping_cases_left_out"] == 16
    assert result["policies"][0]["quality"]["cases"] == 44
    assert result["policies"][0]["improvement_shown"] is False  # it came from those cases
    assert "case-045" not in str(result)


def test_no_improvement_is_claimed_when_the_check_could_not_be_made() -> None:
    unread = HeldOutCheck(unchecked={"intents": "ITEMS_UNAVAILABLE"})

    result = run(rows(FIRST, SECOND), 60, check=unread)

    assert result["held_out"]["status"] == "unverified"
    assert result["held_out"]["evaluation_sets_unchecked"] == {"intents": "ITEMS_UNAVAILABLE"}
    assert result["policies"][0]["quality"]["finding"] == "higher"
    assert result["policies"][0]["improvement_shown"] is False
    assert result["calibration"] == []
    assert any("No improvement is claimed" in note for note in result["notes"])


def test_a_gain_from_a_looser_constraint_is_not_an_improvement() -> None:
    """The same outcomes, but now the reference is the one with the gate."""
    result = run(
        rows(FIRST, SECOND),
        60,
        policies=[
            compared("p1", "gated", gates=[GATE]),
            compared("p2", "ungated"),
        ],
    )

    policy = result["policies"][0]
    assert policy["quality"]["finding"] == "higher"
    assert policy["constraints"]["kept"] is False
    assert policy["constraints"]["loosened"][0]["path"] == "constraints.quality_gates"
    assert policy["improvement_shown"] is False


def test_policies_without_a_gate_use_no_evidence() -> None:
    result = run(rows(FIRST, SECOND), 60, policies=[REFERENCE, compared("p2", "other")])

    assert result["held_out"]["status"] == "no_evidence_used"


def test_priors_are_held_against_what_was_measured() -> None:
    result = run(rows(FIRST, SECOND), 60, snapshot=snapshot(good_rate="1"))

    by_alias = {entry["alias"]: entry for entry in result["calibration"]}
    # 70% of 40 said, 40 of 60 seen: chance explains that.
    assert by_alias["cheap"]["prior"]["rate"] == 0.7
    assert by_alias["cheap"]["consistent"] is True
    # 100% of 40 said, 54 of 60 seen.
    assert by_alias["good"]["measured"] == {
        "rate": 0.9,
        "samples": 60,
        "interval": by_alias["good"]["measured"]["interval"],
    }
    assert by_alias["good"]["difference"] == pytest.approx(-0.1)
    assert by_alias["good"]["interval"]["upper"] > by_alias["good"]["difference"]


def test_an_overconfident_prior_is_found() -> None:
    wrong_half = [i % 2 == 0 for i in range(60)]

    result = run(rows(FIRST, wrong_half), 60)

    good = next(entry for entry in result["calibration"] if entry["alias"] == "good")
    assert good["consistent"] is False
    assert good["interval"]["upper"] < 0


def test_evidence_of_another_version_is_not_calibrated() -> None:
    assert run(rows(FIRST, SECOND), 60, snapshot=snapshot(version=2))["calibration"] == []


def test_a_run_of_one_policy_still_checks_its_priors() -> None:
    result = run([row("p1", i, i < 40) for i in range(60)], 60, policies=[REFERENCE])

    assert result["policies"] == []
    assert [entry["alias"] for entry in result["calibration"]] == ["cheap"]


def test_unlabelled_cases_compare_success_only() -> None:
    policy = run(rows(FIRST, SECOND), 0)["policies"][0]

    assert policy["quality"] is None
    assert policy["failures"] is None
    assert policy["success"]["cases"] == 60


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("Where is my refund?", "where is my  REFUND", True),
        ("Where is my refund?", "Where was my refund?", False),
    ],
)
def test_the_same_words_are_the_same_input(one: str, other: str, same: bool) -> None:
    assert (normalized(one) == normalized(other)) is same
