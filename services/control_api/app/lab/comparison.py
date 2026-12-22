"""Is one policy better than another? Paired, with uncertainty (SPEC.md 7.9, 15.2; ADR 0048).

A live benchmark sends every case to every policy, so the comparison is paired: each
case is judged against itself, and what is uncertain is how the difference would come
out on other cases like these. The first policy of the run is the reference.

Rules that keep the numbers honest:

- **Only measurements are compared.** A simulated run's outcomes are draws from declared
  priors and a replay knows one policy's outcome at a time; an interval over either would
  dress an assumption up as evidence, so they get no comparison.
- **The unit is the case**, by its first call. Repeating a case measures the provider's
  variability, not other cases, and would make the interval falsely narrow.
- **A labelled case counts as correct or not.** A refusal or a failed call is not correct:
  otherwise a policy could improve by declining the hard ones.
- **Held out.** The evidence a quality gate acts on must not come from the cases the
  policies are then judged by. Cases that repeat an evaluation item are left out and
  counted; when that cannot be checked, the comparison says so.
- **A difference is called shown** only when the interval excludes zero and McNemar's exact
  test agrees at the same level. Otherwise it is "not shown", which is not "no difference".
- **Constraints are compared too.** A gain bought by loosening a hard constraint is not an
  improvement of the policy, and is never called one.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from adaptive_router import loosened_constraints
from adaptive_router.snapshots import RoutingSnapshotDocument
from adaptive_router.statistics import (
    CONFIDENCE_LEVEL,
    Interval,
    PairedCounts,
    RateDifference,
    independent_difference,
    mcnemar_exact,
    median,
    median_interval,
    paired_difference,
    wilson_interval,
)

from app.connect import money
from app.lab.benchmarks import Compared

Row = Mapping[str, Any]
SIGNIFICANCE = 1 - CONFIDENCE_LEVEL
# Disagreements listed per policy. The counts are always complete.
MAX_LISTED = 50

HELD_OUT = "held_out"
UNVERIFIED = "unverified"
NO_EVIDENCE = "no_evidence_used"

_NOT_WORD = re.compile(r"\W+")


def normalized(text: str) -> str:
    """The same words in the same order are the same input, whatever the punctuation."""
    return _NOT_WORD.sub(" ", text.casefold()).strip()


@dataclass(frozen=True, slots=True)
class HeldOutCheck:
    """Whether the workload's cases repeat items of the evaluation sets behind its evidence.

    Holds case ids and counts only; the items are opened, compared and dropped by the
    worker. ``overlapping`` is never reported by id: it would say what a set contains."""

    items: int = 0
    # evaluation set -> why its items could not be read
    unchecked: Mapping[str, str] = field(default_factory=dict)
    checked: frozenset[str] = frozenset()
    overlapping: frozenset[str] = frozenset()


def gated_sets(policies: Iterable[Compared], task_classes: Iterable[str]) -> set[str]:
    """The evaluation sets whose results decide what these policies admit."""
    wanted = set(task_classes)
    return {
        gate.evaluation_set
        for policy in policies
        for gate in policy.parsed().constraints.quality_gates
        if gate.task_class in wanted
    }


def _first_calls(rows: Iterable[Row]) -> dict[str, dict[str, Row]]:
    """policy key -> case id -> the case's first measured call."""
    first: dict[str, dict[str, Row]] = {}
    for row in sorted(rows, key=lambda r: int(r["sample"])):
        if row["measurement"] == "measured" or row["outcome"] == "rejected":
            first.setdefault(str(row["policy_key"]), {}).setdefault(str(row["case_id"]), row)
    return first


def _correct(row: Row) -> bool:
    return row.get("quality_pass") is True


def _answered(row: Row) -> bool:
    return bool(row["outcome"] == "succeeded")


def _interval(interval: Interval | None) -> dict[str, float] | None:
    return None if interval is None else interval.to_dict()


def finding(difference: RateDifference | None, p_value: float) -> str:
    if difference is None or not difference.excludes_zero or p_value >= SIGNIFICANCE:
        return "not_shown"
    return "higher" if difference.difference > 0 else "lower"


def paired_rate(
    cases: Sequence[str],
    reference: Mapping[str, Row],
    policy: Mapping[str, Row],
    passed: Callable[[Row], bool],
) -> dict[str, Any] | None:
    if not cases:
        return None
    tally = {(True, True): 0, (True, False): 0, (False, True): 0, (False, False): 0}
    for case in cases:
        tally[passed(reference[case]), passed(policy[case])] += 1
    counts = PairedCounts(
        both=tally[True, True],
        only_first=tally[True, False],
        only_second=tally[False, True],
        neither=tally[False, False],
    )
    difference = paired_difference(counts)
    p_value = mcnemar_exact(counts.only_first, counts.only_second)
    total = counts.total
    first, second = counts.both + counts.only_first, counts.both + counts.only_second
    return {
        "cases": total,
        "reference": {
            "passed": first,
            "rate": round(first / total, 6),
            "interval": wilson_interval(first / total, total).to_dict(),
        },
        "policy": {
            "passed": second,
            "rate": round(second / total, 6),
            "interval": wilson_interval(second / total, total).to_dict(),
        },
        "only_reference": counts.only_first,
        "only_policy": counts.only_second,
        "both": counts.both,
        "neither": counts.neither,
        "difference": None if difference is None else round(difference.difference, 6),
        "interval": None if difference is None else difference.interval.to_dict(),
        "p_value": round(p_value, 6),
        "finding": finding(difference, p_value),
    }


def _latency(pairs: Sequence[tuple[Row, Row]]) -> dict[str, Any]:
    differences = [
        int(policy["latency_ms"]) - int(reference["latency_ms"])
        for reference, policy in pairs
        if reference.get("latency_ms") is not None and policy.get("latency_ms") is not None
    ]
    return {
        "pairs": len(differences),
        "median_difference_ms": median(differences),
        "interval": _interval(median_interval(differences)),
    }


def _cost(pairs: Sequence[tuple[Row, Row]]) -> dict[str, Any]:
    known = [
        (reference, policy)
        for reference, policy in pairs
        if reference.get("cost_usd") is not None and policy.get("cost_usd") is not None
    ]
    # Exact amounts are subtracted; only the statistic works in floats.
    differences = [
        Decimal(str(policy["cost_usd"])) - Decimal(str(reference["cost_usd"]))
        for reference, policy in known
    ]
    middle = median([float(value) for value in differences])
    interval = median_interval([float(value) for value in differences])
    return {
        "pairs": len(known),
        "median_difference_usd": None if middle is None else money(_usd(middle)),
        "interval_usd": None
        if interval is None
        else {"lower": money(_usd(interval.lower)), "upper": money(_usd(interval.upper))},
        "total_difference_usd": money(sum(differences, Decimal(0))),
        "uncertain_pairs": sum(
            bool(reference.get("cost_uncertain") or policy.get("cost_uncertain"))
            for reference, policy in known
        ),
    }


def _usd(value: float) -> Decimal:
    return Decimal(repr(value)).quantize(Decimal("0.0000000001"))


def _how(row: Row) -> str:
    if row["outcome"] == "rejected":
        return "refused"
    if row["outcome"] != "succeeded":
        return "call_failed"
    return "wrong_answer"


def _failures(
    cases: Sequence[str], reference: Mapping[str, Row], policy: Mapping[str, Row]
) -> dict[str, Any]:
    """The labelled cases the two disagree on, and how the wrong side was wrong.

    Case ids, task classes, aliases and codes only: never a prompt or an answer."""

    def listed(wrong: Mapping[str, Row], right: Mapping[str, Row]) -> list[dict[str, Any]]:
        return [
            {
                "case_id": case,
                "task_class": wrong[case]["task_class"],
                "how": _how(wrong[case]),
                "error_code": wrong[case].get("error_code"),
                "served_alias": wrong[case].get("served_alias"),
            }
            for case in cases
            if not _correct(wrong[case]) and _correct(right[case])
        ]

    regressions = listed(policy, reference)
    improvements = listed(reference, policy)
    segments = []
    for task_class in sorted({str(policy[case]["task_class"]) for case in cases}):
        part = [case for case in cases if str(policy[case]["task_class"]) == task_class]
        segments.append(
            {
                "task_class": task_class,
                "cases": len(part),
                "reference_correct": sum(_correct(reference[case]) for case in part),
                "policy_correct": sum(_correct(policy[case]) for case in part),
            }
        )
    wrong = [policy[case] for case in cases if not _correct(policy[case])]
    return {
        "policy_wrong": len(wrong),
        "how": {
            how: sum(_how(row) == how for row in wrong)
            for how in ("wrong_answer", "call_failed", "refused")
        },
        # Right under the reference, wrong under the policy: what an average hides.
        "regressions": regressions[:MAX_LISTED],
        "regression_count": len(regressions),
        "improvements": improvements[:MAX_LISTED],
        "improvement_count": len(improvements),
        "by_task_class": segments,
    }


def calibration(
    snapshot: RoutingSnapshotDocument,
    first: Mapping[str, Mapping[str, Row]],
    labelled: Sequence[str],
    checked: frozenset[str],
) -> list[dict[str, Any]]:
    """Each quality prior against what the deployment got right on held-out cases.

    A prior is a forecast: "this deployment passes 97% of such items". Here the forecast
    meets cases it was not made from. One case counts once per deployment, however many
    policies sent it there."""
    answered: dict[str, dict[str, Row]] = {}
    for key in sorted(first):
        for case in labelled:
            row = first[key].get(case)
            if row is not None and row.get("served_deployment_id"):
                answered.setdefault(str(row["served_deployment_id"]), {}).setdefault(case, row)
    out: list[dict[str, Any]] = []
    by_id = {entry.deployment_id: entry for entry in snapshot.deployments if entry.deployment_id}
    for task_class, evidence in sorted(snapshot.evidence.items()):
        current = {item.name: item.version for item in evidence.evaluation_sets}
        for prior in sorted(
            evidence.quality_results, key=lambda r: (r.evaluation_set, r.deployment_id)
        ):
            entry = by_id.get(prior.deployment_id)
            if (
                entry is None
                or prior.evaluation_set not in checked
                or current.get(prior.evaluation_set) != prior.evaluation_set_version
                or entry.capability_version != prior.capability_version
                or prior.sample_count == 0
            ):
                continue
            rows = [
                row
                for row in answered.get(prior.deployment_id, {}).values()
                if str(row["task_class"]) == task_class
            ]
            if not rows:
                continue
            rate = float(prior.pass_rate)
            correct = sum(_correct(row) for row in rows)
            difference = independent_difference(
                round(rate * prior.sample_count), prior.sample_count, correct, len(rows)
            )
            out.append(
                {
                    "alias": entry.alias,
                    "deployment_id": prior.deployment_id,
                    "task_class": task_class,
                    "evaluation_set": prior.evaluation_set,
                    "evaluation_set_version": prior.evaluation_set_version,
                    "prior": {
                        "rate": round(rate, 6),
                        "samples": prior.sample_count,
                        "interval": wilson_interval(rate, prior.sample_count).to_dict(),
                    },
                    "measured": {
                        "rate": round(correct / len(rows), 6),
                        "samples": len(rows),
                        "interval": wilson_interval(correct / len(rows), len(rows)).to_dict(),
                    },
                    "difference": None if difference is None else round(difference.difference, 6),
                    "interval": None if difference is None else difference.interval.to_dict(),
                    "consistent": difference is None or not difference.excludes_zero,
                }
            )
    return out


def compare(
    *,
    policies: Sequence[Compared],
    rows: Sequence[Row],
    snapshot: RoutingSnapshotDocument,
    labelled: frozenset[str],
    check: HeldOutCheck,
) -> dict[str, Any]:
    """The report's ``comparison`` section for a live run."""
    first = _first_calls(rows)
    reference = policies[0]
    base = first.get(reference.key, {})
    baseline_document = reference.parsed()
    task_classes = {str(row["task_class"]) for row in rows}
    gated = gated_sets(policies, task_classes)
    if not gated:
        status = NO_EVIDENCE
    elif gated <= check.checked:
        status = HELD_OUT
    else:
        status = UNVERIFIED
    usable = labelled - check.overlapping
    compared: list[dict[str, Any]] = []
    for policy in policies[1:]:
        own = first.get(policy.key, {})
        shared = sorted(base.keys() & own.keys())
        judged = [case for case in shared if case in usable]
        served = [
            (base[case], own[case])
            for case in shared
            if _answered(base[case]) and _answered(own[case])
        ]
        quality = paired_rate(judged, base, own, _correct)
        loosened = loosened_constraints(baseline_document, policy.parsed())
        compared.append(
            {
                "key": policy.key,
                "success": paired_rate(shared, base, own, _answered),
                "quality": quality,
                "latency": _latency(served),
                "cost": _cost(served),
                "failures": _failures(judged, base, own) if judged else None,
                "constraints": {
                    "kept": not loosened,
                    "loosened": [
                        {"path": issue.path, "message": issue.message} for issue in loosened
                    ],
                },
                "improvement_shown": bool(
                    quality is not None
                    and quality["finding"] == "higher"
                    and status != UNVERIFIED
                    and not loosened
                ),
            }
        )
    return {
        "reference": reference.key,
        "unit": "case",
        "confidence": CONFIDENCE_LEVEL,
        "labelled_cases": len(labelled),
        "held_out": {
            "status": status,
            "overlapping_cases_left_out": len(labelled & check.overlapping),
            "evaluation_items_compared": check.items,
            "evaluation_sets_checked": sorted(check.checked & gated),
            "evaluation_sets_unchecked": {
                name: check.unchecked.get(name, "NOT_FOUND")
                for name in sorted(gated - check.checked)
            },
        },
        "policies": compared,
        "calibration": calibration(snapshot, first, sorted(usable), check.checked),
        "notes": notes(status, len(compared)),
    }


def notes(status: str, comparisons: int) -> list[str]:
    out = [
        "Each case counts once, by its first call. The intervals describe other cases like "
        "these, not other workloads.",
        "'Not shown' means these cases cannot tell the policies apart; it does not mean they "
        "are equal.",
    ]
    if status == UNVERIFIED:
        out.append(
            "The items behind some of the quality evidence could not be read, so it is not "
            "known whether these cases were held out. No improvement is claimed."
        )
    elif status == HELD_OUT:
        out.append(
            "Cases with the same wording as an evaluation item were left out. Rephrased "
            "duplicates are not detected."
        )
    if comparisons > 1:
        out.append(
            f"{comparisons} policies are compared with the reference, each at "
            f"{CONFIDENCE_LEVEL:.0%}: the chance that at least one difference is a false "
            "alarm is higher than for one."
        )
    return out
