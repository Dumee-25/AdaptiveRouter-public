import json
import math
from typing import Any

import pytest
from pydantic import ValidationError

from adaptive_router import (
    PolicyContext,
    PolicyDocument,
    canonical_json,
    document_hash,
    parse_and_validate,
    parse_policy,
    validate_policy,
)
from adaptive_router.types import EvaluationSetInfo
from tests.builders import gate, make_policy, policy_dict


def codes(report: Any) -> set[str]:
    return {issue.code for issue in report.errors}


def check(**overrides: Any) -> Any:
    document, shape = parse_policy(policy_dict(**overrides))
    assert document is not None, shape
    return validate_policy(document)


# --- the document ----------------------------------------------------------


def test_a_valid_policy_parses_and_validates() -> None:
    document, report = parse_and_validate(policy_dict())

    assert document is not None
    assert report.ok
    assert report.warnings == ()


def test_the_document_is_immutable() -> None:
    document = make_policy()

    with pytest.raises(ValidationError):
        document.name = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        document.routing.strategy = "fixed"  # type: ignore[misc]


@pytest.mark.parametrize(
    "mutation",
    [
        {"unexpected": 1},
        {"routing": {"strategy": "random"}},
        {"routing": {"strategy": "weighted", "surprise": True}},
        {"constraints": {"deadline_ms": 0}},
        {"constraints": {"max_estimated_request_cost_usd": "-1"}},
        {"name": "Has Spaces"},
        {"schema_version": 2},
        {"reliability": {"fallback_after_first_byte": True}},
        {"telemetry": {"prompt_retention": "enabled"}},
        {"execution": {"mode": "execute_code"}},
        {"routing": {"allowed_model_aliases": []}},
    ],
)
def test_malformed_policies_are_rejected(mutation: dict[str, Any]) -> None:
    document, report = parse_policy(policy_dict(**mutation))

    assert document is None
    assert report.errors


def test_shape_errors_do_not_echo_the_input() -> None:
    document, report = parse_policy(policy_dict(name="SENTINEL-NOT-A-VALID-NAME!"))

    assert document is None
    assert "SENTINEL" not in " ".join(issue.message for issue in report.errors)


def test_non_finite_numbers_are_rejected() -> None:
    raw = policy_dict()
    raw["routing"]["objective_weights"]["cost"] = math.nan

    document, report = parse_policy(raw)

    assert document is None
    assert report.errors


def test_canonical_form_and_hash_ignore_field_order() -> None:
    raw = policy_dict()
    shuffled = dict(reversed(list(raw.items())))

    a = PolicyDocument.model_validate(raw)
    b = PolicyDocument.model_validate(shuffled)

    assert canonical_json(a) == canonical_json(b)
    assert document_hash(a) == document_hash(b)
    assert len(document_hash(a)) == 64


def test_the_hash_changes_when_anything_changes() -> None:
    a = make_policy()
    b = make_policy(constraints={"deadline_ms": 24000})

    assert document_hash(a) != document_hash(b)


def test_canonical_json_round_trips_to_the_same_document() -> None:
    document = make_policy(constraints={"quality_gates": [gate()]})

    again = PolicyDocument.model_validate(json.loads(canonical_json(document)))

    assert again == document
    assert document_hash(again) == document_hash(document)


def test_money_is_serialized_as_a_string_not_a_float() -> None:
    payload = json.loads(canonical_json(make_policy()))

    assert payload["constraints"]["max_estimated_request_cost_usd"] == "0.10"


# --- SPEC.md 9.3 rules -----------------------------------------------------


def test_weights_must_sum_to_one() -> None:
    report = check(routing={"objective_weights": {"cost": 0.5, "latency": 0.5, "reliability": 0.5}})

    assert "WEIGHTS_DO_NOT_SUM_TO_ONE" in codes(report)


def test_weights_within_tolerance_are_accepted() -> None:
    weights = {"cost": 0.35, "latency": 0.3, "reliability": 0.25, "quality": 0.1000004}

    assert check(routing={"objective_weights": weights}).ok


def test_a_nonzero_quality_weight_needs_a_missing_quality_treatment() -> None:
    raw = policy_dict()
    del raw["routing"]["missing_quality"]
    document, _ = parse_policy(raw)
    assert document is not None

    report = validate_policy(document)

    assert "MISSING_QUALITY_TREATMENT_REQUIRED" in codes(report)


def test_a_zero_quality_weight_needs_no_treatment() -> None:
    raw = policy_dict(
        routing={
            "objective_weights": {"cost": 0.4, "latency": 0.3, "reliability": 0.3, "quality": 0.0}
        }
    )
    del raw["routing"]["missing_quality"]
    document, _ = parse_policy(raw)
    assert document is not None

    assert validate_policy(document).ok


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"reliability": {"timeout_connect_ms": 12000}}, "TIMEOUTS_INCONSISTENT"),
        ({"reliability": {"timeout_first_byte_ms": 26000}}, "TIMEOUTS_INCONSISTENT"),
        (
            {
                "routing": {
                    "output_token_estimate": {
                        "source": "rolling_average",
                        "min_samples": 5,
                        "default_output_tokens": 2000,
                        "max_output_tokens_bound": 1024,
                    }
                }
            },
            "OUTPUT_ESTIMATE_INCONSISTENT",
        ),
        (
            {"routing": {"allowed_model_aliases": ["fast", "fast"]}},
            "DUPLICATE_ALIAS",
        ),
        (
            {"constraints": {"quality_gates": [gate(), gate()]}},
            "DUPLICATE_GATE",
        ),
    ],
)
def test_cross_field_rules(overrides: dict[str, Any], code: str) -> None:
    assert code in codes(check(**overrides))


@pytest.mark.parametrize(
    ("routing", "code"),
    [
        ({"strategy": "weighted", "objective_weights": None}, "WEIGHTS_REQUIRED"),
        ({"strategy": "weighted", "normalization": None}, "NORMALIZATION_REQUIRED"),
        ({"strategy": "fixed"}, "FIXED_ALIAS_REQUIRED"),
        ({"strategy": "fixed", "fixed_alias": "elsewhere"}, "ALIAS_NOT_IN_POOL"),
        (
            {"strategy": "fixed", "fixed_alias": "fast", "fallback_aliases": ["elsewhere"]},
            "ALIAS_NOT_IN_POOL",
        ),
        ({"strategy": "priority"}, "PRIORITY_REQUIRED"),
        ({"strategy": "priority", "priority_order": ["elsewhere"]}, "ALIAS_NOT_IN_POOL"),
    ],
)
def test_each_strategy_needs_its_own_settings(routing: dict[str, Any], code: str) -> None:
    raw = policy_dict()
    raw["routing"].update(routing)
    document, shape = parse_policy(raw)
    assert document is not None, shape

    assert code in codes(validate_policy(document))


def test_normalization_ranges_must_make_sense() -> None:
    bad = {
        "type": "fixed_bounds",
        "expected_cost_usd": {"min": 0.0001, "max": 0.05},
        "expected_latency_ms": {"min": 100, "max": 15000},
        "reliability": {"min": 0.5, "max": 1.5},
        "quality": {"min": 0.0, "max": 1.0},
    }

    assert "BOUNDS_INVALID" in codes(check(routing={"normalization": bad}))


def test_inverted_bounds_are_a_shape_error() -> None:
    raw = policy_dict()
    raw["routing"]["normalization"]["expected_latency_ms"] = {"min": 500, "max": 100}

    document, report = parse_policy(raw)

    assert document is None
    assert report.errors


# --- rules that need to know the project -------------------------------------


def context(**overrides: Any) -> PolicyContext:
    values: dict[str, Any] = {
        "known_aliases": frozenset({"economy", "fast", "premium"}),
        "provider_by_alias": {"economy": "mock", "fast": "mock", "premium": "mock"},
        "region_by_alias": {"economy": "eu-west", "fast": "eu-west", "premium": "us-east"},
        "task_classes": frozenset({"classify", "summarize"}),
        "evaluation_sets": {
            "classify-set": EvaluationSetInfo("classify-set", 3, "classify", "exact_match")
        },
    }
    values.update(overrides)
    return PolicyContext(**values)


def run(context_: PolicyContext, **overrides: Any) -> Any:
    document, shape = parse_policy(policy_dict(**overrides))
    assert document is not None, shape
    return validate_policy(document, context_)


def test_an_unknown_alias_is_an_error() -> None:
    report = run(context(known_aliases=frozenset({"economy", "fast"})))

    assert "UNKNOWN_ALIAS" in codes(report)


def test_a_provider_allowlist_that_leaves_nothing_is_an_error() -> None:
    report = run(context(), constraints={"provider_allowlist": ["openai"]})

    assert "NO_ELIGIBLE_PROVIDER" in codes(report)


def test_a_region_rule_that_leaves_nothing_is_a_warning() -> None:
    report = run(context(), constraints={"allowed_regions": ["ap-south"]})

    assert report.ok
    assert "NO_ALIAS_IN_ALLOWED_REGION" in {w.code for w in report.warnings}


def test_a_gate_must_name_an_existing_evaluation_set() -> None:
    report = run(
        context(),
        constraints={"quality_gates": [gate(evaluation_set="no-such-set")]},
    )

    assert "UNKNOWN_EVALUATION_SET" in codes(report)


def test_a_gate_task_class_must_be_whitelisted() -> None:
    report = run(
        context(task_classes=frozenset({"summarize"})),
        constraints={"quality_gates": [gate()]},
    )

    assert "UNKNOWN_TASK_CLASS" in codes(report)


def test_a_gate_must_use_a_deterministic_scoring_method() -> None:
    sets = {"classify-set": EvaluationSetInfo("classify-set", 3, "classify", "llm_judge")}

    report = run(context(evaluation_sets=sets), constraints={"quality_gates": [gate()]})

    assert "UNSUPPORTED_SCORING" in codes(report)


def test_a_gate_set_must_be_for_the_same_task_class() -> None:
    sets = {"classify-set": EvaluationSetInfo("classify-set", 3, "summarize", "exact_match")}

    report = run(context(evaluation_sets=sets), constraints={"quality_gates": [gate()]})

    assert "EVALUATION_SET_TASK_CLASS" in codes(report)


def test_a_gate_nobody_passes_is_a_warning_not_a_bypass() -> None:
    report = run(
        context(passing_aliases={"classify-set": frozenset()}),
        constraints={"quality_gates": [gate()]},
    )

    assert report.ok
    assert "NO_ALIAS_PASSES_GATE" in {w.code for w in report.warnings}


def test_general_is_always_a_valid_gate_class() -> None:
    sets = {"g": EvaluationSetInfo("g", 1, "general", "exact_match")}

    report = run(
        context(task_classes=frozenset({"classify"}), evaluation_sets=sets),
        constraints={"quality_gates": [gate(task_class="general", evaluation_set="g")]},
    )

    assert report.ok


# --- quality_basis, added after policies had been published (ADR 0045) -----------------


def test_documents_published_before_quality_basis_keep_their_hash() -> None:
    # Computed with the schema as it was before the field existed.
    assert document_hash(make_policy()) == (
        "645294f69d380598239749358ff8489c3f5d484afb11e960dabfc9e7113989b9"
    )
    assert document_hash(make_policy(constraints={"quality_gates": [gate()]})) == (
        "7dbe6c9e38992ea3cd19ad24fa3667d84efb11dd0561309b10c373c0e4d35495"
    )


def test_a_chosen_basis_is_part_of_the_document() -> None:
    plain = make_policy()
    spelled_out = make_policy(routing={"quality_basis": "pass_rate"})
    bounded = make_policy(routing={"quality_basis": "lower_bound"})

    assert document_hash(plain) == document_hash(spelled_out)
    assert document_hash(bounded) != document_hash(plain)
    stored = json.loads(canonical_json(bounded))
    assert stored["routing"]["quality_basis"] == "lower_bound"
    assert PolicyDocument.model_validate(stored) == bounded


def test_a_lower_bound_gate_that_no_sample_can_pass_is_an_error() -> None:
    report = check(
        constraints={"quality_gates": [gate(quality_basis="lower_bound", **{"min_pass_rate": "1"})]}
    )

    assert codes(report) == {"GATE_UNREACHABLE"}


def test_a_lower_bound_gate_with_too_few_samples_warns_with_the_number_needed() -> None:
    report = check(
        constraints={"quality_gates": [gate(min_samples=20, quality_basis="lower_bound")]}
    )

    assert report.ok
    assert [issue.code for issue in report.warnings] == ["GATE_NEEDS_MORE_SAMPLES"]
    assert "73 samples" in report.warnings[0].message


def test_a_basis_nothing_uses_is_pointed_out() -> None:
    report = check(
        routing={"strategy": "lowest_estimated_cost", "quality_basis": "lower_bound"},
    )

    assert [issue.code for issue in report.warnings] == ["QUALITY_BASIS_UNUSED"]
