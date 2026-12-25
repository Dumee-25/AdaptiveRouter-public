"""A benchmark run's report, digests and exports (SPEC.md 15.2, ADR 0030).

The report is computed from the run's result rows and nothing else, so it can be
recomputed and checked against them: the smoke test does exactly that. Latency is
exact nearest-rank with its sample count, like Insights; spend is split into what
was calculated and what is an upper bound; quality appears only where it was
measured. Every row keeps its ``measurement`` label.
"""

import csv
import hashlib
import io
import json
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from adaptive_router.snapshots import RoutingSnapshotDocument, canonical

from app.connect import money
from app.lab.benchmarks import LABELS, LATENCY_SIGMA, Compared

RESULT_COLUMNS = (
    "policy_key",
    "sample",
    "case_id",
    "repetition",
    "task_class",
    "selected_alias",
    "selection_reason",
    "outcome",
    "error_code",
    "served_alias",
    "served_deployment_id",
    "attempts",
    "fallback",
    "latency_ms",
    "ttfb_ms",
    "cost_usd",
    "cost_uncertain",
    "quality_pass",
    "measurement",
    "request_id",
)

_RATE_PLACES = Decimal("0.0001")


def plain(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row as JSON-safe values (Decimals and ids as text), in column order."""
    out: dict[str, Any] = {}
    for column in RESULT_COLUMNS:
        value = row.get(column)
        if isinstance(value, Decimal):
            value = money(value)
        elif value is not None and not isinstance(value, (str, int, bool, float)):
            value = str(value)
        out[column] = value
    return out


def _sorted(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted((plain(row) for row in rows), key=lambda r: (r["policy_key"], r["sample"]))


def results_digest(rows: Iterable[Mapping[str, Any]]) -> str:
    """SHA-256 of every row: equal for runs whose results are equal, row for row."""
    return hashlib.sha256(canonical(_sorted(rows)).encode("utf-8")).hexdigest()


def decisions_digest(rows: Iterable[Mapping[str, Any]]) -> str:
    """SHA-256 of what each policy chose for each sample, without outcomes."""
    chosen = [
        [row["policy_key"], row["sample"], row["selected_alias"], row["selection_reason"]]
        for row in _sorted(rows)
    ]
    return hashlib.sha256(canonical(chosen).encode("utf-8")).hexdigest()


def nearest_rank(values: Sequence[int], quantile: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(quantile * len(ordered)) - 1)]


def _rate(numerator: int, denominator: int) -> str | None:
    if denominator == 0:
        return None
    return str((Decimal(numerator) / Decimal(denominator)).quantize(_RATE_PLACES))


def _distribution(values: list[int]) -> dict[str, Any]:
    return {
        "p50": nearest_rank(values, 0.50),
        "p95": nearest_rank(values, 0.95),
        "samples": len(values),
    }


def _spread(values: Sequence[Any]) -> dict[str, Any] | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return {"min": str(min(present)), "max": str(max(present))}


def repetitions_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Each repetition on its own, and the spread between them (SPEC.md 15.2: median, p95
    and variability over repeated runs). None for a run of one repetition."""
    groups: dict[int, list[Mapping[str, Any]]] = {}
    for row in rows:
        groups.setdefault(int(row.get("repetition", 1)), []).append(row)
    if len(groups) < 2:
        return None
    runs: list[dict[str, Any]] = []
    for repetition in sorted(groups):
        part = groups[repetition]
        unknown = sum(1 for row in part if row["outcome"] == "unknown")
        succeeded = [row for row in part if row["outcome"] == "succeeded"]
        latencies = [int(r["latency_ms"]) for r in succeeded if r.get("latency_ms") is not None]
        runs.append(
            {
                "repetition": repetition,
                "samples": len(part),
                "success_rate": _rate(len(succeeded), len(part) - unknown),
                "latency_ms": _distribution(latencies),
            }
        )
    return {
        "runs": runs,
        "spread": {
            "success_rate": _spread(
                [None if r["success_rate"] is None else Decimal(r["success_rate"]) for r in runs]
            ),
            "p50_ms": _spread([r["latency_ms"]["p50"] for r in runs]),
            "p95_ms": _spread([r["latency_ms"]["p95"] for r in runs]),
        },
    }


def policy_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    outcomes = Counter(str(row["outcome"]) for row in rows)
    known = len(rows) - outcomes["unknown"]
    executed = [row for row in rows if row["outcome"] in ("succeeded", "failed")]
    succeeded = [row for row in rows if row["outcome"] == "succeeded"]
    calculated = Decimal(0)
    upper_bound = Decimal(0)
    costed = 0
    for row in rows:
        cost = row.get("cost_usd")
        if cost is None or row["outcome"] == "rejected":
            continue
        costed += 1
        amount = Decimal(str(cost))
        if row.get("cost_uncertain"):
            upper_bound += amount
        else:
            calculated += amount
    measured_quality = [row for row in rows if row.get("quality_pass") is not None]
    passed = sum(1 for row in measured_quality if row["quality_pass"])
    total = calculated + upper_bound
    return {
        "samples": len(rows),
        "outcomes": {
            name: outcomes[name] for name in ("succeeded", "failed", "rejected", "unknown")
        },
        # Over the samples whose outcome is known: a refusal counts against a policy.
        "success_rate": _rate(len(succeeded), known),
        "latency_ms": _distribution(
            [int(row["latency_ms"]) for row in succeeded if row.get("latency_ms") is not None]
        ),
        "ttfb_ms": _distribution(
            [int(row["ttfb_ms"]) for row in succeeded if row.get("ttfb_ms") is not None]
        ),
        "fallback_rate": _rate(sum(1 for row in executed if row.get("fallback")), len(executed)),
        "mean_attempts": None
        if not executed
        else str(
            (Decimal(sum(int(row["attempts"]) for row in executed)) / len(executed)).quantize(
                Decimal("0.01")
            )
        ),
        "cost": {
            "calculated_usd": money(calculated),
            "upper_bound_usd": money(upper_bound),
            "uncertain": upper_bound > 0,
            "samples": costed,
            "mean_per_success_usd": money(total / len(succeeded)) if succeeded else None,
        },
        "quality": None
        if not measured_quality
        else {
            "samples": len(measured_quality),
            "passed": passed,
            "pass_rate": _rate(passed, len(measured_quality)),
        },
        "selections": dict(
            sorted(Counter(str(r["selected_alias"]) for r in rows if r["selected_alias"]).items())
        ),
        "served": dict(
            sorted(Counter(str(r["served_alias"]) for r in rows if r["served_alias"]).items())
        ),
        "measurement": dict(sorted(Counter(str(row["measurement"]) for row in rows).items())),
        "repetitions": repetitions_summary(rows),
        "errors": dict(
            sorted(Counter(str(row["error_code"]) for row in rows if row["error_code"]).items())
        ),
    }


def snapshot_summary(snapshot: RoutingSnapshotDocument) -> dict[str, Any]:
    """Which deployments, versions, prices and priors the run decided from."""
    deployments = []
    for entry in snapshot.deployments:
        rate = entry.rate_card
        latency = entry.latency
        deployments.append(
            {
                "alias": entry.alias,
                "deployment_id": entry.deployment_id,
                "deployment_name": entry.deployment_name,
                "model_id": entry.model_id,
                "provider": entry.provider,
                "capability_version": entry.capability_version,
                "enabled": entry.enabled,
                "circuit_open": entry.circuit_open,
                "rate_card": None
                if rate is None
                else {
                    "rate_card_id": rate.rate_card_id,
                    "source": rate.source,
                    "verified": rate.verified,
                    "input_per_million_usd": str(rate.input_per_million),
                    "output_per_million_usd": str(rate.output_per_million),
                },
                "latency_prior": None
                if latency is None
                else {
                    "source": latency.source,
                    "verified": latency.verified,
                    "ttfb_ms": latency.ttfb_ms,
                    "ms_per_output_token": str(latency.ms_per_output_token),
                },
                "reliability": entry.reliability,
            }
        )
    return {
        "captured_at": snapshot.captured_at.isoformat(),
        "digest": snapshot.digest(),
        "schema_version": snapshot.schema_version,
        "deployments": deployments,
        "budget_remaining_usd": None
        if snapshot.budget_remaining_usd is None
        else str(snapshot.budget_remaining_usd),
    }


def caveats(
    kind: str,
    snapshot: RoutingSnapshotDocument,
    *,
    synthetic: bool,
    extra: Sequence[str] = (),
) -> list[str]:
    notes: list[str] = []
    if kind == "simulated":
        notes += [
            "Outcomes are simulated from the snapshot's declared priors (reliability and "
            "latency); they are not measurements of any model.",
            f"Simulated latency varies around the prior: lognormal, sigma {LATENCY_SIGMA}, "
            "drawn from the run's seed.",
            "A failed attempt is assumed to fail at its first byte and to cost nothing; "
            "every failure is treated as transient.",
            "Budgets are not applied: a simulation spends nothing.",
            "Quality is not measured in a simulation.",
        ]
        missing = sorted(e.alias for e in snapshot.deployments if e.reliability is None)
        if missing:
            notes.append(
                "No reliability prior, so simulated as always succeeding: " + ", ".join(missing)
            )
    elif kind == "replayed":
        notes += [
            "Each recorded request is re-decided from the snapshot captured for this run, "
            "not from the state at the time of the request.",
            "Where a policy's first choice is the deployment the request really started "
            "on, the recorded outcome is shown as measured. Otherwise only the estimate "
            "is known: the outcome is unknown and cost and latency are estimates.",
            "Budgets are not applied when re-deciding.",
        ]
    else:
        notes += [
            "Every sample was a real call through the gateway: metered, charged to the "
            "project's budgets and recorded in the ledger with origin 'lab'.",
            "Decisions come from the stored snapshot; the gateway checked each call "
            "against the live state and refused what was no longer eligible.",
            "Latency is measured by the gateway from the start of the call; time to first "
            "byte only for streamed cases.",
        ]
    unverified = sorted(
        e.alias
        for e in snapshot.deployments
        if e.rate_card is not None and not e.rate_card.verified
    )
    if unverified:
        notes.append("Prices are declared, not verified, for: " + ", ".join(unverified))
    if synthetic:
        notes.append("The workload is synthetic: written to exercise routing, not real traffic.")
    notes.extend(extra)
    notes.append(
        "Results describe these deployments as configured in this project; they say "
        "nothing about other models or other projects."
    )
    return notes


def build_report(
    *,
    run: Mapping[str, Any],
    snapshot: RoutingSnapshotDocument,
    policies: Sequence[Compared],
    rows: Sequence[Mapping[str, Any]],
    synthetic: bool,
    extra_caveats: Sequence[str] = (),
    comparison: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    kind = str(run["kind"])
    by_policy: dict[str, list[Mapping[str, Any]]] = {policy.key: [] for policy in policies}
    for row in rows:
        by_policy.setdefault(str(row["policy_key"]), []).append(row)
    samples = len({row["sample"] for row in rows})
    reproducibility = {
        "simulated": "results: the same snapshot, policies, samples and seed give the same "
        "results digest",
        "replayed": "results: the frozen samples and the stored snapshot give the same "
        "results digest",
        "live": "decisions: the same snapshot, policies and samples give the same decisions "
        "digest; measurements differ from run to run",
    }[kind]
    return {
        "kind": kind,
        "label": LABELS[kind],
        "name": run["name"],
        "workload": run.get("workload"),
        "window": run.get("window"),
        "seed": run["seed"],
        "repetitions": run["repetitions"],
        "sample_size": samples,
        "policies": [
            {
                "key": policy.key,
                "label": policy.label,
                "kind": policy.kind,
                "name": policy.name,
                "version": policy.version,
                "policy_version_id": policy.policy_version_id,
                "document_hash": policy.document_hash,
                "derived_from": policy.derived_from,
                "strategy": policy.document.get("routing", {}).get("strategy"),
                "allowed_model_aliases": policy.document.get("routing", {}).get(
                    "allowed_model_aliases"
                ),
                # The hard constraints, as published: what decides eligibility.
                "eligibility": policy.document.get("constraints"),
                "attempts": {
                    "max_total_attempts": policy.document.get("reliability", {}).get(
                        "max_total_attempts"
                    ),
                    "fallback_before_first_byte": policy.document.get("reliability", {}).get(
                        "fallback_before_first_byte"
                    ),
                },
                "summary": policy_summary(by_policy.get(policy.key, [])),
            }
            for policy in policies
        ],
        # Paired differences from the first policy, with intervals. Measured runs only.
        "comparison": None if comparison is None else dict(comparison),
        "snapshot": snapshot_summary(snapshot),
        "cost_estimator": {
            "method": "adaptive_router.feature_extraction.cost_usd over each deployment's "
            "rate card in the snapshot",
            "input_tokens": "chars_div_4_heuristic",
            "output_tokens": "the policy's output-token rule over the snapshot's observed "
            "output lengths",
            "rate_card_ids": sorted(
                {
                    str(e.rate_card.rate_card_id)
                    for e in snapshot.deployments
                    if e.rate_card is not None and e.rate_card.rate_card_id
                }
            ),
        },
        "caveats": caveats(kind, snapshot, synthetic=synthetic, extra=extra_caveats),
        "reproducibility": reproducibility,
        "results_digest": results_digest(rows),
        "decisions_digest": decisions_digest(rows),
    }


def export_json(header: Mapping[str, Any], rows: Iterable[Mapping[str, Any]]) -> str:
    return json.dumps({"run": header, "results": _sorted(rows)}, indent=2, ensure_ascii=False)


def export_csv(kind: str, rows: Iterable[Mapping[str, Any]]) -> str:
    """One line per result; the first column repeats the run's label on every line, so a
    row copied out of the file still says how it was obtained."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(("run_label", *RESULT_COLUMNS))
    for row in _sorted(rows):
        writer.writerow(
            (LABELS[kind], *("" if row[c] is None else _cell(row[c]) for c in RESULT_COLUMNS))
        )
    return buffer.getvalue()


def _cell(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    # A spreadsheet must never read a cell as a formula.
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text
