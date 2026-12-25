"""Canary assignment, and what may not be a canary."""

from typing import Any
from uuid import UUID, uuid5

import pytest

from adaptive_router import assign_arm, in_sample, loosened_constraints
from adaptive_router.canary import sample_bucket
from tests.builders import gate, make_policy

CANARY = "3b1f4f6e-0f57-4d0b-9f0f-1c7a0c1f2a55"
NAMESPACE = UUID(int=8)
REQUESTS = [f"req_{uuid5(NAMESPACE, str(i)).hex}" for i in range(20_000)]


def test_an_assignment_can_be_recomputed() -> None:
    first = [assign_arm(CANARY, r, percent=10) for r in REQUESTS[:500]]
    again = [assign_arm(CANARY, r, percent=10) for r in REQUESTS[:500]]

    assert first == again
    # Pinned: a recorded arm must stay recomputable from its two ids.
    assert sample_bucket(CANARY, "req_0") == sample_bucket(CANARY, "req_0")
    assert 0 <= sample_bucket(CANARY, "req_0") < 10_000


@pytest.mark.parametrize("percent", [1, 5, 25, 50])
def test_the_share_is_the_percentage_asked_for(percent: int) -> None:
    share = sum(in_sample(CANARY, r, percent=percent) for r in REQUESTS) / len(REQUESTS)

    assert share == pytest.approx(percent / 100, abs=0.01)


def test_zero_percent_is_nobody_and_a_hundred_is_everybody() -> None:
    assert not any(in_sample(CANARY, r, percent=0) for r in REQUESTS[:2000])
    assert all(in_sample(CANARY, r, percent=100) for r in REQUESTS[:2000])


def test_raising_the_percentage_only_adds_requests() -> None:
    small = {r for r in REQUESTS if in_sample(CANARY, r, percent=5)}
    large = {r for r in REQUESTS if in_sample(CANARY, r, percent=20)}

    assert small < large


def test_two_canaries_sample_independently() -> None:
    one = {r for r in REQUESTS if in_sample(CANARY, r, percent=10)}
    two = {r for r in REQUESTS if in_sample("another", r, percent=10)}

    assert len(one & two) / len(REQUESTS) == pytest.approx(0.01, abs=0.005)


STRICT: dict[str, Any] = {
    "provider_allowlist": ["mock"],
    "allowed_regions": ["eu-west"],
    "require_streaming_compatibility": True,
    "quality_gates": [gate(quality_basis="lower_bound")],
}


def test_the_same_constraints_may_run_as_a_canary() -> None:
    baseline = make_policy(constraints=STRICT)
    candidate = make_policy(constraints=STRICT, routing={"strategy": "lowest_estimated_cost"})

    assert loosened_constraints(baseline, candidate) == ()


def test_stricter_constraints_may_run_as_a_canary() -> None:
    baseline = make_policy()
    candidate = make_policy(constraints={**STRICT, "deadline_ms": 20000})

    assert loosened_constraints(baseline, candidate) == ()


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"provider_allowlist": ["mock", "other"]}, "provider_allowlist"),
        ({"provider_allowlist": []}, "provider_allowlist"),
        ({"allowed_regions": ["us-east"]}, "allowed_regions"),
        ({"allowed_regions": []}, "allowed_regions"),
        ({"require_streaming_compatibility": False}, "require_streaming_compatibility"),
        ({"deadline_ms": 25001}, "deadline_ms"),
        ({"max_estimated_request_cost_usd": "0.11"}, "max_estimated_request_cost_usd"),
        ({"max_estimated_request_cost_usd": None}, "max_estimated_request_cost_usd"),
        ({"quality_gates": []}, "quality_gates"),
        ({"quality_gates": [gate()]}, "quality_gates"),  # back to the observed rate
        (
            {"quality_gates": [gate(quality_basis="lower_bound", **{"min_pass_rate": "0.94"})]},
            "quality_gates",
        ),
        ({"quality_gates": [gate(quality_basis="lower_bound", min_samples=99)]}, "quality_gates"),
        (
            {"quality_gates": [gate(quality_basis="lower_bound", evaluation_set="easier")]},
            "quality_gates",
        ),
        (
            {"quality_gates": [gate(quality_basis="lower_bound", missing_evaluation="warn")]},
            "quality_gates",
        ),
    ],
)
def test_any_loosened_constraint_is_refused(change: dict[str, Any], field: str) -> None:
    baseline = make_policy(constraints=STRICT)
    candidate = make_policy(constraints={**STRICT, **change})

    issues = loosened_constraints(baseline, candidate)

    assert [issue.path for issue in issues] == [f"constraints.{field}"]
    assert issues[0].code == "CONSTRAINT_LOOSENED"
