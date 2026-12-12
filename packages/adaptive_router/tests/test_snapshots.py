"""The stored routing snapshot: a document Lab decides from, again and again."""

import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from adaptive_router import OutputTokenStats, TokenStat, decide
from adaptive_router.snapshots import (
    RoutingSnapshotDocument,
    SnapshotError,
    SnapshotEvaluationSet,
    SnapshotEvidence,
    SnapshotQualityResult,
    SnapshotTokenStat,
    entry_for,
    task_classes_of,
)
from tests.builders import (
    NOW,
    default_candidates,
    evaluation_set,
    gate,
    inputs,
    make_policy,
    quality_result,
    request,
)

IDS = {"economy": "d-economy", "fast": "d-fast", "premium": "d-premium"}


def snapshot(evidence: dict[str, SnapshotEvidence] | None = None) -> RoutingSnapshotDocument:
    return RoutingSnapshotDocument(
        captured_at=NOW,
        deployments=[
            entry_for(candidate, deployment_id=IDS[alias], host="mock-llm", model_id="m")
            for alias, candidate in default_candidates().items()
        ],
        evidence=evidence
        if evidence is not None
        else {"general": SnapshotEvidence(), "classify": SnapshotEvidence()},
    )


def test_a_snapshot_rebuilds_the_candidates_it_was_taken_from() -> None:
    assert snapshot().candidates() == default_candidates()


def test_a_snapshot_survives_a_json_round_trip_unchanged() -> None:
    original = snapshot(
        {
            "classify": SnapshotEvidence(
                evaluation_sets=[SnapshotEvaluationSet(**vars_of(evaluation_set()))],
                quality_results=[
                    SnapshotQualityResult(
                        evaluation_set="classify-set",
                        evaluation_set_version=3,
                        deployment_id="d-fast",
                        capability_version=1,
                        sample_count=200,
                        pass_rate=Decimal("0.97"),
                        evaluated_at=NOW,
                    )
                ],
                output_by_deployment={"d-fast": SnapshotTokenStat(sample_count=60, average=42.5)},
                output_task_class=SnapshotTokenStat(sample_count=90, average=40.0),
            )
        }
    )

    text = original.canonical_json()
    restored = RoutingSnapshotDocument.model_validate(json.loads(text))

    assert restored == original
    assert restored.digest() == original.digest()
    assert restored.canonical_json() == text


def test_decisions_from_the_snapshot_match_decisions_from_live_inputs() -> None:
    policy = make_policy(constraints={"quality_gates": [gate()]})
    live = inputs(
        policy=policy,
        request_=request(task_class="classify"),
        evaluation_sets={"classify-set": evaluation_set()},
        quality_results=(quality_result("fast"), quality_result("premium", rate="0.90")),
        output_stats=OutputTokenStats(
            by_deployment={"fast": TokenStat(60, 42.5)}, task_class=TokenStat(90, 40.0)
        ),
    )
    stored = snapshot(
        {
            "classify": SnapshotEvidence(
                evaluation_sets=[SnapshotEvaluationSet(**vars_of(evaluation_set()))],
                quality_results=[
                    stored_result("d-fast", "0.97"),
                    stored_result("d-premium", "0.90"),
                ],
                output_by_deployment={"d-fast": SnapshotTokenStat(sample_count=60, average=42.5)},
                output_task_class=SnapshotTokenStat(sample_count=90, average=40.0),
            )
        }
    )

    from_snapshot = decide(stored.inputs(request(task_class="classify"), policy))
    from_live = decide(live)

    assert without_timing(from_snapshot.to_dict()) == without_timing(from_live.to_dict())
    assert from_snapshot.selected == "fast"
    premium = from_snapshot.candidate("premium")
    assert premium is not None and premium.reasons == ("QUALITY_GATE_FAILED",)


def test_evidence_for_a_deployment_outside_the_catalog_is_ignored() -> None:
    stored = snapshot(
        {"classify": SnapshotEvidence(quality_results=[stored_result("d-retired", "1.0")])}
    )

    built = stored.inputs(request(task_class="classify"), make_policy())

    assert built.quality_results == ()


def test_a_task_class_the_snapshot_did_not_capture_is_an_error() -> None:
    with pytest.raises(SnapshotError):
        snapshot({"general": SnapshotEvidence()}).inputs(
            request(task_class="classify"), make_policy()
        )


def test_the_budget_can_be_left_out_of_a_simulation() -> None:
    stored = snapshot().model_copy(update={"budget_remaining_usd": Decimal("0")})

    assert decide(stored.inputs(request(), make_policy())).selected is None
    assert decide(stored.inputs(request(), make_policy(), apply_budget=False)).selected == "fast"


def test_the_digest_changes_when_anything_the_engine_reads_changes() -> None:
    before = snapshot()
    entries = list(before.deployments)
    entries[0] = entries[0].model_copy(update={"reliability": 0.5})
    after = before.model_copy(update={"deployments": entries})

    assert before.digest() != after.digest()


def test_unknown_fields_are_rejected() -> None:
    payload = json.loads(snapshot().canonical_json())
    payload["deployments"][0]["api_key"] = "x"

    with pytest.raises(ValidationError, match="api_key"):
        RoutingSnapshotDocument.model_validate(payload)


def test_the_task_classes_a_workload_needs_are_sorted_and_unique() -> None:
    requests = [request(task_class="summarize"), request(), request(task_class="classify")]

    assert task_classes_of(requests) == ["classify", "general", "summarize"]


def stored_result(deployment_id: str, rate: str) -> SnapshotQualityResult:
    return SnapshotQualityResult(
        evaluation_set="classify-set",
        evaluation_set_version=3,
        deployment_id=deployment_id,
        capability_version=1,
        sample_count=200,
        pass_rate=Decimal(rate),
        evaluated_at=NOW,
    )


def vars_of(info: object) -> dict[str, object]:
    return {
        name: getattr(info, name) for name in ("name", "version", "task_class", "scoring_method")
    }


def without_timing(payload: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in payload.items() if key != "evaluation_ms"}
