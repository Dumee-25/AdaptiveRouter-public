"""Benchmark runs: routing policies compared over one set of samples (SPEC.md 15, ADR 0030).

Every run decides each sample under each policy with the pure engine, from **one
stored routing snapshot**, so the decisions are reproducible: the same snapshot,
policies and samples give the same decisions, wherever and whenever they run. What
differs between the three kinds is how the outcome of each decision is known, and
each result row says which (``measurement``):

- ``simulated``: drawn from the snapshot's declared priors (reliability, latency) with
  a seeded generator. The same seed gives the same results, digest for digest.
- ``replayed``: recorded requests from the ledger, re-decided. Where a policy's first
  choice is the one the request really took, the recorded outcome is shown
  (``measured``); otherwise only the estimate is known and the outcome is
  ``unknown``.
- ``live``: a real call through the gateway for every sample (``measured``), metered
  and charged like any other request, and labelled "live measured".

Nothing here reads or writes content: samples are features (lengths, roles, flags),
and the live runner fetches a workload case's messages only to send them.
"""

import copy
import hashlib
import math
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adaptive_router import PolicyConfigurationError, PolicyDocument, decide
from adaptive_router.explain import Decision
from adaptive_router.policies import document_hash
from adaptive_router.snapshots import RoutingSnapshotDocument, SnapshotError
from adaptive_router.types import Candidate
from adaptive_router.validation import parse_policy

from app.lab.workloads import Sample, routing_request

KINDS = ("simulated", "replayed", "live")
LABELS = {"simulated": "simulated", "replayed": "replayed", "live": "live measured"}
BASELINES = ("cheapest", "fastest", "priority", "fixed")
# Spread of simulated latencies around the declared prior: lognormal, this sigma.
LATENCY_SIGMA = 0.25
MAX_TARGETS = 10


@dataclass(frozen=True, slots=True)
class Compared:
    """One policy under comparison, frozen into the run when it is created."""

    key: str
    label: str
    kind: str  # published | baseline
    name: str
    version: int | None
    policy_version_id: str | None
    document_hash: str
    document: dict[str, Any]
    derived_from: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "policy_version_id": self.policy_version_id,
            "document_hash": self.document_hash,
            "document": self.document,
            "derived_from": self.derived_from,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Compared":
        return cls(
            key=str(data["key"]),
            label=str(data["label"]),
            kind=str(data["kind"]),
            name=str(data["name"]),
            version=data.get("version"),
            policy_version_id=data.get("policy_version_id"),
            document_hash=str(data["document_hash"]),
            document=dict(data["document"]),
            derived_from=data.get("derived_from"),
        )

    def parsed(self) -> PolicyDocument:
        document, report = parse_policy(self.document)
        if document is None:
            raise ValueError(f"policy {self.key} is not a valid document: {report}")
        return document


def published(
    key: str, name: str, version: int, version_id: str, document: dict[str, Any]
) -> Compared:
    parsed, _ = parse_policy(document)
    digest = document_hash(parsed) if parsed is not None else ""
    return Compared(
        key=key,
        label=f"{name} v{version}",
        kind="published",
        name=name,
        version=version,
        policy_version_id=version_id,
        document_hash=digest,
        document=document,
    )


def baseline(key: str, reference: Compared, strategy: str, alias: str | None) -> dict[str, Any]:
    """The reference policy with only its strategy changed: the same pool, the same hard
    constraints (gates, budgets, regions) and the same attempt rules. A baseline never
    gets a looser constraint than the policy it is compared with."""
    document = copy.deepcopy(reference.document)
    routing = document["routing"]
    for field in (
        "objective_weights",
        "normalization",
        "missing_quality",
        "fixed_alias",
        "fallback_aliases",
        "priority_order",
    ):
        routing.pop(field, None)
    if strategy == "cheapest":
        routing["strategy"] = "lowest_estimated_cost"
    elif strategy == "fastest":
        routing["strategy"] = "lowest_predicted_latency"
    elif strategy == "priority":
        routing["strategy"] = "priority"
        routing["priority_order"] = list(routing["allowed_model_aliases"])
    elif strategy == "fixed":
        routing["strategy"] = "fixed"
        routing["fixed_alias"] = alias
    else:
        raise ValueError(f"unknown baseline {strategy!r}")
    suffix = f"-{strategy}" if alias is None else f"-fixed-{alias}"
    document["name"] = (str(reference.document["name"])[: 63 - len(suffix)] + suffix)[:63]
    return document


def baseline_compared(
    key: str, reference: Compared, strategy: str, alias: str | None, document: dict[str, Any]
) -> Compared:
    parsed, _ = parse_policy(document)
    label = f"baseline: {strategy}" + (f" {alias}" if alias else "")
    return Compared(
        key=key,
        label=f"{label} (from {reference.label})",
        kind="baseline",
        name=str(document["name"]),
        version=None,
        policy_version_id=None,
        document_hash=document_hash(parsed) if parsed is not None else "",
        document=document,
        derived_from=reference.key,
    )


# --- decisions ------------------------------------------------------------------------------


def candidates_for(
    snapshot: RoutingSnapshotDocument, allowed_deployments: frozenset[str] | None
) -> dict[str, Candidate]:
    """All of the snapshot's deployments, or (live runs) those the gateway may call."""
    return {
        entry.alias: entry.candidate()
        for entry in snapshot.deployments
        if allowed_deployments is None or (entry.deployment_id or "") in allowed_deployments
    }


def decide_sample(
    snapshot: RoutingSnapshotDocument,
    policy: PolicyDocument,
    sample: Sample,
    candidates: Mapping[str, Candidate],
) -> Decision | str:
    """The engine's decision, or the code of why none could be made."""
    request = routing_request(sample.features, now=snapshot.captured_at)
    try:
        inputs = snapshot.inputs(request, policy, candidates=candidates, apply_budget=False)
        return decide(inputs)
    except SnapshotError:
        return "TASK_CLASS_UNKNOWN"
    except PolicyConfigurationError:
        return "POLICY_INVALID"


def _row(sample: Sample, key: str, decision: Decision | str, **values: Any) -> dict[str, Any]:
    selected = None if isinstance(decision, str) else decision.selected
    reason = "NO_DECISION" if isinstance(decision, str) else decision.selection_reason
    row: dict[str, Any] = {
        "policy_key": key,
        "sample": sample.index,
        "case_id": sample.case_id[:100],
        "repetition": sample.repetition,
        "task_class": str(sample.features["task_class"]),
        "selected_alias": selected,
        "selection_reason": str(reason)[:64],
        "outcome": "rejected",
        "error_code": None,
        "served_alias": None,
        "served_deployment_id": None,
        "attempts": 0,
        "fallback": False,
        "latency_ms": None,
        "ttfb_ms": None,
        "cost_usd": None,
        "cost_uncertain": False,
        "quality_pass": None,
        "measurement": "simulated",
        "request_id": None,
    }
    row.update(values)
    return row


def rejected(
    sample: Sample, key: str, decision: Decision | str, measurement: str
) -> dict[str, Any]:
    code = decision if isinstance(decision, str) else "NO_ELIGIBLE_DEPLOYMENT"
    return _row(sample, key, decision, error_code=code, measurement=measurement)


# --- simulated ------------------------------------------------------------------------------


def _unit(seed: int, *parts: object) -> float:
    """A number in [0, 1) that depends only on its inputs: no shared generator state, so
    a sample's draw does not depend on which samples or policies came before it."""
    text = ":".join(str(part) for part in (seed, *parts))
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") >> 11) / float(1 << 53)


def _normal(seed: int, *parts: object) -> float:
    first = max(_unit(seed, "n1", *parts), 1e-12)
    second = _unit(seed, "n2", *parts)
    return math.sqrt(-2.0 * math.log(first)) * math.cos(2.0 * math.pi * second)


def simulate_sample(
    snapshot: RoutingSnapshotDocument,
    policy: PolicyDocument,
    key: str,
    sample: Sample,
    decision: Decision | str,
    seed: int,
) -> dict[str, Any]:
    """One simulated request. Draws are keyed by (seed, sample, deployment, attempt), so
    two policies that send a sample to the same deployment see the same outcome there:
    the comparison measures the routing, not the luck of the draw."""
    if isinstance(decision, str) or decision.selected is None:
        return rejected(sample, key, decision, "simulated")
    ranking = list(decision.ranking)
    reliability_rules = policy.reliability
    alias = ranking[0]
    tried: list[str] = []
    elapsed = 0.0
    timing_known = True
    for attempt in range(reliability_rules.max_total_attempts):
        tried.append(alias)
        entry = snapshot.deployment(alias)
        evaluation = decision.candidate(alias)
        reliability = (
            evaluation.reliability
            if evaluation is not None and evaluation.reliability is not None
            else (entry.reliability if entry is not None else None)
        )
        succeeded = reliability is None or _unit(seed, "ok", sample.index, alias, attempt) < (
            reliability
        )
        prior = entry.latency if entry is not None else None
        first_byte: float | None = None
        if prior is None:
            timing_known = False
        else:
            noise = math.exp(LATENCY_SIGMA * _normal(seed, "ttfb", sample.index, alias, attempt))
            first_byte = prior.ttfb_ms * noise
        if succeeded:
            tokens = (
                evaluation.output_tokens.tokens
                if evaluation is not None and evaluation.output_tokens is not None
                else 0
            )
            latency_ms = ttfb_ms = None
            if prior is not None and first_byte is not None and timing_known:
                noise = math.exp(LATENCY_SIGMA * _normal(seed, "gen", sample.index, alias, attempt))
                generation = float(prior.ms_per_output_token) * tokens * noise
                ttfb_ms = round(elapsed + first_byte)
                latency_ms = round(elapsed + first_byte + generation)
            cost = evaluation.estimated_cost_usd if evaluation is not None else None
            return _row(
                sample,
                key,
                decision,
                outcome="succeeded",
                served_alias=alias,
                served_deployment_id=entry.deployment_id if entry is not None else None,
                attempts=len(tried),
                fallback=len(set(tried)) > 1,
                latency_ms=latency_ms,
                ttfb_ms=ttfb_ms,
                cost_usd=cost,
                measurement="simulated",
            )
        elapsed += first_byte or 0.0
        position = ranking.index(alias)
        if reliability_rules.fallback_before_first_byte and position + 1 < len(ranking):
            alias = ranking[position + 1]
        elif not reliability_rules.retry_transient_statuses:
            break
    return _row(
        sample,
        key,
        decision,
        outcome="failed",
        error_code="SIMULATED_UPSTREAM_FAILURE",
        attempts=len(tried),
        fallback=len(set(tried)) > 1,
        latency_ms=round(elapsed) if timing_known else None,
        measurement="simulated",
    )


def simulate(
    snapshot: RoutingSnapshotDocument,
    policies: Sequence[tuple[str, PolicyDocument]],
    samples: Sequence[Sample],
    seed: int,
) -> list[dict[str, Any]]:
    candidates = candidates_for(snapshot, None)
    rows: list[dict[str, Any]] = []
    for key, policy in policies:
        for sample in samples:
            decision = decide_sample(snapshot, policy, sample, candidates)
            rows.append(simulate_sample(snapshot, policy, key, sample, decision, seed))
    return rows


# --- replayed -------------------------------------------------------------------------------


def replay(
    snapshot: RoutingSnapshotDocument,
    policies: Sequence[tuple[str, PolicyDocument]],
    samples: Sequence[Sample],
) -> list[dict[str, Any]]:
    """Recorded requests re-decided. A sample's ``recorded`` block is the request's outcome
    as the ledger has it (metadata only)."""
    candidates = candidates_for(snapshot, None)
    rows: list[dict[str, Any]] = []
    for key, policy in policies:
        for sample in samples:
            decision = decide_sample(snapshot, policy, sample, candidates)
            if isinstance(decision, str) or decision.selected is None:
                rows.append(rejected(sample, key, decision, "estimated"))
                continue
            recorded: Mapping[str, Any] = sample.features.get("recorded") or {}
            if decision.selected == recorded.get("selected_alias"):
                status = recorded.get("status")
                cost = recorded.get("cost_usd")
                rows.append(
                    _row(
                        sample,
                        key,
                        decision,
                        outcome="succeeded" if status == "succeeded" else "failed",
                        error_code=None if status == "succeeded" else recorded.get("error_code"),
                        served_alias=recorded.get("served_alias"),
                        served_deployment_id=recorded.get("served_deployment_id"),
                        attempts=int(recorded.get("attempts") or 0),
                        fallback=bool(recorded.get("fallback")),
                        latency_ms=recorded.get("duration_ms"),
                        ttfb_ms=recorded.get("first_byte_ms"),
                        cost_usd=None if cost is None else Decimal(str(cost)),
                        cost_uncertain=bool(recorded.get("cost_uncertain")),
                        measurement="measured",
                        request_id=recorded.get("request_id"),
                    )
                )
                continue
            evaluation = decision.candidate(decision.selected)
            entry = snapshot.deployment(decision.selected)
            rows.append(
                _row(
                    sample,
                    key,
                    decision,
                    outcome="unknown",
                    served_alias=None,
                    served_deployment_id=entry.deployment_id if entry is not None else None,
                    latency_ms=evaluation.predicted_latency_ms if evaluation else None,
                    cost_usd=evaluation.estimated_cost_usd if evaluation else None,
                    measurement="estimated",
                    request_id=recorded.get("request_id"),
                )
            )
    return rows


# --- live -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LiveCall:
    sample: Sample
    key: str
    decision: Decision | str
    # (alias, deployment id) in the order the gateway may try them
    targets: tuple[tuple[str, str], ...]
    # What the call can cost at most: every attempt at the dearest target's reservation.
    bound_usd: Decimal


def interleaved(
    policies: Sequence[tuple[str, PolicyDocument]], samples: Sequence[Sample], seed: int
) -> Iterator[tuple[Sample, str, PolicyDocument]]:
    """The order a live run calls in: sample by sample, every policy's call for one sample
    before the next sample, the policies in an order drawn from the seed for each sample.

    Provider conditions drift while a run goes on (SPEC.md 15.2); running one policy's
    samples and then the next's would let that drift pass for a difference between them.
    """
    for sample in samples:
        order = sorted(policies, key=lambda item: _unit(seed, "order", sample.index, item[0]))
        for key, policy in order:
            yield sample, key, policy


def live_plan(
    snapshot: RoutingSnapshotDocument,
    policies: Sequence[tuple[str, PolicyDocument]],
    samples: Sequence[Sample],
    allowed_deployments: frozenset[str],
    seed: int,
) -> Iterator[LiveCall]:
    """Every call a live run would make, decided now from the stored snapshot, in the
    order it makes them (``interleaved``). The creation check and the run use this same
    plan, so the bound checked up front is the bound the run is held to."""
    candidates = candidates_for(snapshot, allowed_deployments)
    for sample, key, policy in interleaved(policies, samples, seed):
        attempts = policy.reliability.max_total_attempts
        decision = decide_sample(snapshot, policy, sample, candidates)
        if isinstance(decision, str) or decision.selected is None:
            yield LiveCall(sample, key, decision, (), Decimal(0))
            continue
        width = attempts if policy.reliability.fallback_before_first_byte else 1
        targets: list[tuple[str, str]] = []
        dearest = Decimal(0)
        for alias in decision.ranking[: min(width, MAX_TARGETS)]:
            entry = snapshot.deployment(alias)
            evaluation = decision.candidate(alias)
            if entry is None or entry.deployment_id is None:
                continue
            targets.append((alias, entry.deployment_id))
            if evaluation is not None and evaluation.reservation_cost_usd is not None:
                dearest = max(dearest, evaluation.reservation_cost_usd)
        yield LiveCall(sample, key, decision, tuple(targets), dearest * attempts)


def live_row(call: LiveCall, answer: Any, quality_pass: bool | None) -> dict[str, Any]:
    """A result row from the gateway's answer (``ExecuteAnswer``)."""
    if answer.status == "refused":
        return _row(
            call.sample,
            call.key,
            call.decision,
            outcome="rejected",
            error_code=answer.code,
            measurement="measured",
        )
    selected = None if isinstance(call.decision, str) else call.decision.selected
    return _row(
        call.sample,
        call.key,
        call.decision,
        outcome="succeeded" if answer.status == "succeeded" else "failed",
        error_code=answer.code if answer.status != "succeeded" else None,
        served_alias=answer.served_alias,
        served_deployment_id=str(answer.served_deployment_id)
        if answer.served_deployment_id
        else None,
        attempts=answer.attempts,
        fallback=answer.served_alias is not None and answer.served_alias != selected,
        latency_ms=answer.duration_ms,
        ttfb_ms=answer.ttfb_ms,
        cost_usd=answer.cost_usd,
        cost_uncertain=answer.cost_uncertain,
        quality_pass=quality_pass,
        measurement="measured",
        request_id=answer.request_id,
    )
