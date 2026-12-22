"""Evaluation sets and evaluation runs: the evidence quality gates act on (ADR 0031).

An evaluation set's items are **write-only**: this API seals each one to the Lab
worker's public key as it arrives and never returns it. Only the worker holds the
private key; it opens an item for the one call that scores it and keeps nothing.
A new version replaces the items (the old ones are deleted), and an operator can
purge them at any time; results already recorded remain, labelled with the version
they were measured on.

A run calls each chosen deployment once per item, through the gateway, with a
fixed single-alias policy (no gates, no fallback: the deployment itself is what is
measured), scores the answer deterministically and stores only the outcome. When a
deployment's items are all scored, its result is upserted into
``quality_gate_results`` with ``source = 'lab'`` and an audit event: from then on
every quality-gated policy that names the set judges that deployment by it.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from adaptive_router.feature_extraction import cost_usd, estimate_input_tokens
from adaptive_router.snapshots import RoutingSnapshotDocument, SnapshotDeployment, canonical
from adaptive_router.types import RateCard
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from tenax_security.lab_data import LabDataOpener, LabDataSealer, item_context
from tenax_security.vault import VaultError

from app import audit
from app.lab.comparison import HeldOutCheck, normalized
from app.lab.gateway import LabGateway
from app.lab.scoring import score
from app.lab.workloads import Workload
from app.models import (
    EvaluationItem,
    EvaluationRun,
    EvaluationRunItem,
    EvaluationSet,
    QualityGateResult,
)

logger = logging.getLogger("tenax.control_api.lab.evaluations")

# Ordinal 0 of a version is its instructions; items are numbered from 1.
INSTRUCTIONS_ORDINAL = 0
MAX_ITEMS = 500
MAX_INPUT_CHARS = 16_000
DEFAULT_MAX_OUTPUT_TOKENS = 256
WORKER_ACTOR = "system:lab-worker"
# An evaluation call's own limits: generous for a local model, bounded all the same.
_DEADLINE_MS = 120_000


class LabRunError(Exception):
    """A run cannot go on; ``code`` is stored on the run (never a message with content)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ItemContent:
    input: str
    expected: Any


def content_digest(instructions: str | None, items: Sequence[ItemContent]) -> str:
    payload = {
        "instructions": instructions,
        "items": [{"input": item.input, "expected": item.expected} for item in items],
    }
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def store_version(
    session: Session,
    sealer: LabDataSealer,
    evaluation_set: EvaluationSet,
    *,
    version: int,
    instructions: str | None,
    items: Sequence[ItemContent],
    now: datetime,
) -> None:
    """Seal and store one version's items, deleting any earlier version's."""
    session.execute(
        delete(EvaluationItem).where(EvaluationItem.evaluation_set_id == evaluation_set.id)
    )
    org_id, set_id = evaluation_set.org_id, evaluation_set.id
    for ordinal, item in enumerate(items, start=1):
        plaintext = json.dumps({"input": item.input, "expected": item.expected}, sort_keys=True)
        session.add(
            EvaluationItem(
                org_id=org_id,
                project_id=evaluation_set.project_id,
                evaluation_set_id=set_id,
                set_version=version,
                ordinal=ordinal,
                sealed=sealer.seal(
                    plaintext, context=item_context(org_id, set_id, version, ordinal)
                ),
                # What the call sends for this item: the instructions and the input.
                input_chars=len(item.input) + len(instructions or ""),
            )
        )
    evaluation_set.instructions_sealed = (
        None
        if not instructions
        else sealer.seal(
            instructions,
            context=item_context(org_id, set_id, version, INSTRUCTIONS_ORDINAL),
        )
    )
    evaluation_set.version = version
    evaluation_set.item_count = len(items)
    evaluation_set.content_digest = content_digest(instructions, items)
    evaluation_set.items_purged_at = None
    evaluation_set.updated_at = now


def purge_items(session: Session, evaluation_set: EvaluationSet, now: datetime) -> int:
    removed = session.execute(
        delete(EvaluationItem).where(EvaluationItem.evaluation_set_id == evaluation_set.id)
    )
    evaluation_set.instructions_sealed = None
    evaluation_set.items_purged_at = now
    evaluation_set.updated_at = now
    return int(getattr(removed, "rowcount", 0) or 0)


def evaluation_policy(alias: str, max_output_tokens: int) -> dict[str, Any]:
    """One alias, no gates, no fallback: what is measured is that deployment alone."""
    return {
        "schema_version": 1,
        "name": "lab-evaluation",
        "routing": {
            "strategy": "fixed",
            "allowed_model_aliases": [alias],
            "fixed_alias": alias,
            "output_token_estimate": {
                "source": "rolling_average",
                "min_samples": 1,
                "default_output_tokens": max_output_tokens,
                "max_output_tokens_bound": max_output_tokens,
            },
        },
        "constraints": {"deadline_ms": _DEADLINE_MS},
        "reliability": {
            "max_total_attempts": 2,
            "retry_transient_statuses": [429, 502, 503, 504],
            "fallback_before_first_byte": False,
            "timeout_connect_ms": 5_000,
            "timeout_first_byte_ms": 90_000,
        },
    }


def _rate(entry: SnapshotDeployment) -> RateCard | None:
    candidate = entry.candidate()
    return candidate.rate_card


def call_bound(
    entry: SnapshotDeployment, input_chars: int, max_output_tokens: int
) -> Decimal | None:
    """An estimated upper bound on one call: every output token used, input estimated."""
    rate = _rate(entry)
    if rate is None:
        return None
    tokens = estimate_input_tokens(input_chars).tokens
    # Two attempts at most (the evaluation policy), each billed in full in the worst case.
    return cost_usd(rate, input_tokens=tokens, output_tokens=max_output_tokens) * 2


def targets_in(
    snapshot: RoutingSnapshotDocument, deployment_ids: Sequence[UUID]
) -> dict[UUID, SnapshotDeployment]:
    """Each deployment's entry in the snapshot (an alias that serves it), if any."""
    found: dict[UUID, SnapshotDeployment] = {}
    for entry in sorted(snapshot.deployments, key=lambda e: e.alias):
        if entry.deployment_id is None:
            continue
        deployment_id = UUID(entry.deployment_id)
        if deployment_id in deployment_ids:
            found.setdefault(deployment_id, entry)
    return found


@dataclass(slots=True)
class _Tally:
    passed: int = 0
    failed: int = 0
    errors: int = 0
    stopped: str | None = None


def _instructions(opener: LabDataOpener, evaluation_set: EvaluationSet, version: int) -> str | None:
    if evaluation_set.instructions_sealed is None:
        return None
    return opener.open(
        evaluation_set.instructions_sealed,
        context=item_context(
            evaluation_set.org_id, evaluation_set.id, version, INSTRUCTIONS_ORDINAL
        ),
    )


def held_out_check(
    session: Session,
    *,
    project_id: UUID,
    snapshot: RoutingSnapshotDocument,
    workload: Workload,
    opener: LabDataOpener | None,
) -> HeldOutCheck:
    """Which of the workload's cases repeat an item of the evaluation sets behind the
    snapshot's quality evidence (SPEC.md 7.9: dataset leakage checks).

    Items are opened here, in the worker, compared in memory and dropped; what leaves is
    a count, and case ids that the report never lists."""
    inputs: dict[str, set[str]] = {}
    for case in workload.cases:
        for message in case.messages:
            if message.role == "user":
                inputs.setdefault(normalized(message.content), set()).add(case.id)
    unchecked: dict[str, str] = {}
    checked: set[str] = set()
    overlapping: set[str] = set()
    items = 0
    versions = {
        found.name: found.version
        for evidence in snapshot.evidence.values()
        for found in evidence.evaluation_sets
    }
    for name, version in sorted(versions.items()):
        evaluation_set = session.scalar(
            select(EvaluationSet).where(
                EvaluationSet.project_id == project_id, EvaluationSet.name == name
            )
        )
        if evaluation_set is None or evaluation_set.version != version:
            unchecked[name] = "VERSION_CHANGED"
            continue
        rows = session.scalars(
            select(EvaluationItem).where(
                EvaluationItem.evaluation_set_id == evaluation_set.id,
                EvaluationItem.set_version == version,
            )
        ).all()
        if not rows or len(rows) != evaluation_set.item_count:
            unchecked[name] = "ITEMS_UNAVAILABLE"
            continue
        if opener is None:
            unchecked[name] = "LAB_DATA_KEYS_MISSING"
            continue
        try:
            for row in rows:
                context = item_context(row.org_id, evaluation_set.id, version, row.ordinal)
                content = json.loads(opener.open(row.sealed, context=context))
                overlapping |= inputs.get(normalized(str(content["input"])), set())
        except (VaultError, ValueError, KeyError):
            unchecked[name] = "ITEMS_UNREADABLE"
            continue
        checked.add(name)
        items += len(rows)
    return HeldOutCheck(
        items=items,
        unchecked=unchecked,
        checked=frozenset(checked),
        overlapping=frozenset(overlapping),
    )


def execute_run(
    session: Session,
    run: EvaluationRun,
    *,
    gateway: LabGateway,
    opener: LabDataOpener,
    clock: Callable[[], datetime],
    heartbeat: Callable[[], None],
) -> None:
    """Score every target on every item, then record each target's result. Commits as it
    goes, so the run's progress and heartbeat are visible while it runs."""
    evaluation_set = session.get(EvaluationSet, run.evaluation_set_id)
    if evaluation_set is None:  # pragma: no cover - the foreign key prevents it
        raise LabRunError("EVALUATION_SET_NOT_FOUND")
    items = session.scalars(
        select(EvaluationItem)
        .where(
            EvaluationItem.evaluation_set_id == evaluation_set.id,
            EvaluationItem.set_version == run.set_version,
        )
        .order_by(EvaluationItem.ordinal)
    ).all()
    if not items:
        raise LabRunError("ITEMS_UNAVAILABLE")
    try:
        instructions = _instructions(opener, evaluation_set, run.set_version)
    except VaultError as exc:
        raise LabRunError("ITEMS_UNREADABLE") from exc
    answer = gateway.snapshot(
        org_id=run.org_id, project_id=run.project_id, task_classes=[evaluation_set.task_class]
    )
    if not answer.found or answer.snapshot is None:
        raise LabRunError("PROJECT_NOT_FOUND")
    snapshot = RoutingSnapshotDocument.model_validate(answer.snapshot)
    max_output = evaluation_set.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS
    method = evaluation_set.scoring_method
    budget = Decimal(run.max_spend_usd)
    summary: list[dict[str, Any]] = []

    for target in run.targets:
        deployment_id = UUID(str(target["deployment_id"]))
        alias = str(target["alias"])
        entry = snapshot.deployment(alias)
        tally = _Tally()
        if entry is None or entry.deployment_id != str(deployment_id):
            tally.stopped = "CATALOG_CHANGED"
        policy = evaluation_policy(alias, max_output)
        for item in items if tally.stopped is None else ():
            bound = call_bound(entry, item.input_chars, max_output) if entry else None
            if bound is None:
                tally.stopped = "PRICE_UNKNOWN"
                break
            if Decimal(run.spent_usd) + bound > budget:
                tally.stopped = "SPEND_LIMIT_REACHED"
                break
            try:
                content = json.loads(
                    opener.open(
                        item.sealed,
                        context=item_context(
                            run.org_id, evaluation_set.id, run.set_version, item.ordinal
                        ),
                    )
                )
            except (VaultError, ValueError) as exc:
                raise LabRunError("ITEMS_UNREADABLE") from exc
            messages = [{"role": "system", "content": instructions}] if instructions else []
            messages.append({"role": "user", "content": str(content["input"])})
            reply = gateway.execute(
                {
                    "org_id": str(run.org_id),
                    "project_id": str(run.project_id),
                    "purpose": "evaluation",
                    "task_class": evaluation_set.task_class,
                    "policy": policy,
                    "targets": [{"alias": alias, "deployment_id": str(deployment_id)}],
                    "messages": messages,
                    "max_tokens": max_output,
                    "temperature": 0,
                    "stream": False,
                }
            )
            if reply.status == "refused":
                # Nothing was sent: the deployment cannot be evaluated now (an open
                # circuit, the budget, the catalog changed). No result is recorded.
                tally.stopped = reply.code or "REFUSED"
                break
            if reply.status == "succeeded":
                outcome = (
                    "pass" if score(method, content.get("expected"), reply.content) else "fail"
                )
            else:
                outcome = "error"
            if outcome == "pass":
                tally.passed += 1
            elif outcome == "fail":
                tally.failed += 1
            else:
                tally.errors += 1
            session.add(
                EvaluationRunItem(
                    run_id=run.id,
                    deployment_id=deployment_id,
                    ordinal=item.ordinal,
                    org_id=run.org_id,
                    project_id=run.project_id,
                    outcome=outcome,
                    error_code=reply.code if outcome == "error" else None,
                    request_id=reply.request_id,
                    duration_ms=reply.duration_ms,
                    cost_usd=reply.cost_usd,
                )
            )
            if reply.cost_usd is not None:
                run.spent_usd = Decimal(run.spent_usd) + reply.cost_usd
            run.spent_uncertain = run.spent_uncertain or reply.cost_uncertain
            run.heartbeat_at = clock()
            session.commit()
            heartbeat()
        summary.append(_record(session, run, evaluation_set, target, entry, tally, clock()))
        run.summary = list(summary)
        session.commit()

    if all(entry["recorded"] is False for entry in summary):
        codes = {str(entry["stopped"]) for entry in summary if entry["stopped"]}
        raise LabRunError(codes.pop() if len(codes) == 1 else "NO_RESULT_RECORDED")


def _record(
    session: Session,
    run: EvaluationRun,
    evaluation_set: EvaluationSet,
    target: dict[str, Any],
    entry: SnapshotDeployment | None,
    tally: _Tally,
    now: datetime,
) -> dict[str, Any]:
    scored = tally.passed + tally.failed + tally.errors
    out: dict[str, Any] = {
        "deployment_id": str(target["deployment_id"]),
        "alias": target["alias"],
        "deployment_name": target.get("deployment_name"),
        "sample_count": scored,
        "passed_count": tally.passed,
        "failed_count": tally.failed,
        "error_count": tally.errors,
        "pass_rate": None,
        "passed": None,
        "recorded": False,
        "stopped": tally.stopped,
    }
    if tally.stopped is not None or scored == 0 or entry is None:
        return out
    # A call that failed is a failure: the gate measures what callers would get.
    pass_rate = (Decimal(tally.passed) / Decimal(scored)).quantize(Decimal("0.00001"))
    passed: bool | None = None
    if evaluation_set.pass_bar is not None:
        passed = pass_rate >= Decimal(evaluation_set.pass_bar) and scored >= (
            evaluation_set.min_samples or 1
        )
    deployment_id = UUID(str(target["deployment_id"]))
    existing = session.scalar(
        select(QualityGateResult).where(
            QualityGateResult.evaluation_set_id == evaluation_set.id,
            QualityGateResult.evaluation_set_version == run.set_version,
            QualityGateResult.deployment_id == deployment_id,
            QualityGateResult.capability_version == entry.capability_version,
        )
    )
    previous = None if existing is None else str(existing.pass_rate)
    if existing is None:
        existing = QualityGateResult(
            org_id=run.org_id,
            project_id=run.project_id,
            evaluation_set_id=evaluation_set.id,
            evaluation_set_version=run.set_version,
            deployment_id=deployment_id,
            capability_version=entry.capability_version,
        )
        session.add(existing)
    existing.sample_count = scored
    existing.pass_rate = pass_rate
    existing.evaluated_at = now
    existing.source = "lab"
    existing.run_id = run.id
    existing.passed = passed
    existing.error_count = tally.errors
    audit.record(
        session,
        org_id=run.org_id,
        project_id=run.project_id,
        actor=WORKER_ACTOR,
        event="lab.quality_result_recorded",
        subject=f"evaluation_set:{evaluation_set.id}",
        metadata={
            "evaluation_run_id": str(run.id),
            "evaluation_set_version": run.set_version,
            "deployment_id": str(deployment_id),
            "capability_version": entry.capability_version,
            "sample_count": scored,
            "pass_rate": str(pass_rate),
            "previous_pass_rate": previous,
            "requested_by": None if run.requested_by is None else str(run.requested_by),
        },
    )
    out.update(
        pass_rate=str(pass_rate),
        passed=passed,
        recorded=True,
        capability_version=entry.capability_version,
    )
    return out
