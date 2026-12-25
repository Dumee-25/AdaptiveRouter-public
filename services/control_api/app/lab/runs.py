"""Executing Lab runs: claim, execute, finish, and declare lost what stopped (ADR 0030).

Runs are rows in PostgreSQL. The Lab worker claims the oldest queued run with
``FOR UPDATE SKIP LOCKED`` (so several workers never take the same one), marks it
running and keeps a heartbeat on it while it works. A running run whose heartbeat
stops (the worker died) is declared failed with ``WORKER_LOST``; it is not resumed,
because a live run's calls are not repeatable.

Nothing here runs on the gateway's request path: the worker is its own process, and
its live calls are ordinary governed requests to the gateway.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from adaptive_router.snapshots import RoutingSnapshotDocument
from sqlalchemy import Engine, and_, func, select, update
from sqlalchemy.orm import Session
from tenax_security.lab_data import LabDataOpener

from app.lab import evaluations, workloads
from app.lab.benchmarks import Compared, live_plan, live_row, rejected, replay, simulate
from app.lab.comparison import compare
from app.lab.evaluations import LabRunError
from app.lab.gateway import LabGateway, LabGatewayUnavailable
from app.lab.report import build_report
from app.lab.scoring import score
from app.models import (
    BenchmarkResult,
    BenchmarkRun,
    EvaluationRun,
    InferenceRequest,
    RoutingDecision,
    UpstreamAttempt,
)

logger = logging.getLogger("tenax.control_api.lab.runs")

MAX_REPLAY_SAMPLES = 2000


@dataclass(slots=True)
class WorkerContext:
    engine: Engine
    gateway: LabGateway
    opener: LabDataOpener | None
    clock: Callable[[], datetime]
    heartbeat: Callable[[], None] = lambda: None


# --- the queue ------------------------------------------------------------------------------


def _oldest_queued[T: (BenchmarkRun, EvaluationRun)](session: Session, model: type[T]) -> T | None:
    return session.scalars(
        select(model)
        .where(model.status == "queued")
        .order_by(model.created_at, model.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()


def claim(engine: Engine, now: datetime) -> tuple[str, UUID] | None:
    """Take the oldest queued run of either kind, or nothing."""
    with Session(engine) as session, session.begin():
        benchmark = _oldest_queued(session, BenchmarkRun)
        evaluation = _oldest_queued(session, EvaluationRun)
        run: BenchmarkRun | EvaluationRun
        if benchmark is not None and (
            evaluation is None or benchmark.created_at <= evaluation.created_at
        ):
            run, kind = benchmark, "benchmark"
        elif evaluation is not None:
            run, kind = evaluation, "evaluation"
        else:
            return None
        run.status = "running"
        run.started_at = now
        run.heartbeat_at = now
        return kind, run.id


def sweep_lost(engine: Engine, now: datetime, stale_after: timedelta) -> int:
    """Fail every running run whose heartbeat is older than ``stale_after``."""
    cutoff = now - stale_after
    lost = 0
    with Session(engine) as session, session.begin():
        for model in (BenchmarkRun, EvaluationRun):
            result = session.execute(
                update(model)
                .where(model.status == "running", model.heartbeat_at < cutoff)
                .values(status="failed", error_code="WORKER_LOST", finished_at=now)
            )
            lost += int(getattr(result, "rowcount", 0) or 0)
    return lost


def _run(session: Session, kind: str, run_id: UUID) -> BenchmarkRun | EvaluationRun | None:
    if kind == "benchmark":
        return session.get(BenchmarkRun, run_id)
    return session.get(EvaluationRun, run_id)


def execute(kind: str, run_id: UUID, context: WorkerContext) -> str:
    """Run one claimed run to its end. Returns its final status."""
    with Session(context.engine) as session:
        run = _run(session, kind, run_id)
        if run is None:
            return "missing"
        code: str | None = None
        try:
            if isinstance(run, BenchmarkRun):
                execute_benchmark(session, run, context)
            else:
                if context.opener is None:
                    raise LabRunError("LAB_DATA_KEYS_MISSING")
                evaluations.execute_run(
                    session,
                    run,
                    gateway=context.gateway,
                    opener=context.opener,
                    clock=context.clock,
                    heartbeat=context.heartbeat,
                )
        except LabRunError as exc:
            code = exc.code
        except LabGatewayUnavailable:
            code = "GATEWAY_UNAVAILABLE"
        except Exception:
            # The type only: an exception's text could carry something it should not.
            logger.exception("lab %s run %s failed unexpectedly", kind, run_id)
            code = "INTERNAL_ERROR"
        if code is not None:
            session.rollback()
            run = _run(session, kind, run_id)
            if run is None:  # pragma: no cover
                return "missing"
        now = context.clock()
        status = "failed" if code is not None else "succeeded"
        run.status = status
        run.error_code = code
        run.finished_at = now
        run.heartbeat_at = now
        session.commit()
        logger.info("lab %s run %s finished status=%s code=%s", kind, run_id, status, code or "-")
        return status


# --- benchmarks -----------------------------------------------------------------------------


def _uuid(value: Any) -> UUID | None:
    return None if value in (None, "") else UUID(str(value))


def _result(run: BenchmarkRun, row: Mapping[str, Any]) -> BenchmarkResult:
    cost = row.get("cost_usd")
    return BenchmarkResult(
        run_id=run.id,
        org_id=run.org_id,
        project_id=run.project_id,
        policy_key=row["policy_key"],
        sample=row["sample"],
        case_id=row["case_id"],
        repetition=row["repetition"],
        task_class=row["task_class"],
        selected_alias=row["selected_alias"],
        selection_reason=row["selection_reason"],
        outcome=row["outcome"],
        error_code=row["error_code"],
        served_alias=row["served_alias"],
        served_deployment_id=_uuid(row["served_deployment_id"]),
        attempts=row["attempts"],
        fallback=row["fallback"],
        latency_ms=row["latency_ms"],
        ttfb_ms=row["ttfb_ms"],
        cost_usd=None if cost is None else Decimal(str(cost)),
        cost_uncertain=row["cost_uncertain"],
        quality_pass=row["quality_pass"],
        measurement=row["measurement"],
        request_id=row["request_id"],
    )


def run_header(run: BenchmarkRun) -> dict[str, Any]:
    return {
        "kind": run.kind,
        "name": run.name,
        "seed": run.seed,
        "repetitions": run.repetitions,
        "workload": None
        if run.workload_name is None
        else {
            "name": run.workload_name,
            "version": run.workload_version,
            "digest": run.workload_digest,
            "synthetic": True,
        },
        "window": None
        if run.window_start is None or run.window_end is None
        else {"start": run.window_start.isoformat(), "end": run.window_end.isoformat()},
    }


def _replay_caveats(frozen: Mapping[str, Any]) -> list[str]:
    selection = frozen.get("replay") or {}
    notes = []
    if selection.get("excluded_explicit_alias"):
        notes.append(
            f"Requests that named a model alias are not routed and were left out: "
            f"{selection['excluded_explicit_alias']}."
        )
    if selection.get("without_decision"):
        notes.append(
            f"Requests without a stored decision (dropped under load, or rejected before "
            f"routing) were left out: {selection['without_decision']}."
        )
    if selection.get("inferred_features"):
        notes.append(
            f"Decisions recorded before explanation schema 3 lack request features; for "
            f"{selection['inferred_features']} of them the input length is inferred from "
            "the estimated input tokens (x4) and the roles as user only."
        )
    if selection.get("truncated"):
        notes.append(
            f"The window held more requests than a replay reads; the first "
            f"{MAX_REPLAY_SAMPLES} were used."
        )
    return notes


def execute_benchmark(session: Session, run: BenchmarkRun, context: WorkerContext) -> None:
    frozen = run.snapshot
    snapshot = RoutingSnapshotDocument.model_validate(frozen["document"])
    compared = [Compared.from_json(item) for item in run.policies]
    try:
        policies = [(item.key, item.parsed()) for item in compared]
    except ValueError as exc:
        raise LabRunError("POLICY_INVALID") from exc
    samples = workloads.expand(list(run.cases or []), run.repetitions)
    if not samples:
        raise LabRunError("NO_SAMPLES")

    if run.kind == "simulated":
        rows = simulate(snapshot, policies, samples, run.seed)
        session.add_all(_result(run, row) for row in rows)
    elif run.kind == "replayed":
        rows = replay(snapshot, policies, samples)
        session.add_all(_result(run, row) for row in rows)
    else:
        rows = _execute_live(session, run, snapshot, compared, policies, samples, context)

    extra = _replay_caveats(frozen) if run.kind == "replayed" else []
    comparison: dict[str, Any] | None = None
    if run.kind == "live":
        comparison = _comparison(session, run, snapshot, compared, rows, context)
        allowed = frozen.get("live_allowed_deployment_ids") or []
        extra.append(
            f"Only deployments the operator lets Lab call were considered: {len(allowed)} of "
            f"{len(snapshot.deployments)} aliases' deployments."
        )
    report = build_report(
        run=run_header(run),
        snapshot=snapshot,
        policies=compared,
        rows=rows,
        synthetic=run.kind != "replayed",
        extra_caveats=extra,
        comparison=comparison,
    )
    run.report = report
    run.results_digest = report["results_digest"]
    run.decisions_digest = report["decisions_digest"]
    session.flush()


def _live_workload(run: BenchmarkRun) -> workloads.Workload:
    workload = workloads.find(str(run.workload_name), int(run.workload_version or 0))
    if workload is None or workload.digest() != run.workload_digest:
        raise LabRunError("WORKLOAD_CHANGED")
    return workload


def _comparison(
    session: Session,
    run: BenchmarkRun,
    snapshot: RoutingSnapshotDocument,
    compared: Sequence[Compared],
    rows: Sequence[Mapping[str, Any]],
    context: WorkerContext,
) -> dict[str, Any]:
    workload = _live_workload(run)
    return compare(
        policies=compared,
        rows=rows,
        snapshot=snapshot,
        labelled=frozenset(
            case.id for case in workload.cases if case.expected is not None and case.scoring_method
        ),
        check=evaluations.held_out_check(
            session,
            project_id=run.project_id,
            snapshot=snapshot,
            workload=workload,
            opener=context.opener,
        ),
    )


def _execute_live(
    session: Session,
    run: BenchmarkRun,
    snapshot: RoutingSnapshotDocument,
    compared: Sequence[Compared],
    policies: Sequence[tuple[str, Any]],
    samples: Sequence[workloads.Sample],
    context: WorkerContext,
) -> list[dict[str, Any]]:
    workload = _live_workload(run)
    allowed = frozenset(str(item) for item in run.snapshot.get("live_allowed_deployment_ids", []))
    by_key = {item.key: item for item in compared}
    limit = Decimal(run.max_spend_usd or 0)
    rows: list[dict[str, Any]] = []
    for call in live_plan(snapshot, policies, samples, allowed, int(run.seed)):
        if not call.targets:
            row = rejected(call.sample, call.key, call.decision, "estimated")
        else:
            if Decimal(run.spent_usd) + call.bound_usd > limit:
                session.commit()
                raise LabRunError("SPEND_LIMIT_REACHED")
            case = workload.case(call.sample.case_id)
            if case is None:  # pragma: no cover - the digest pins the cases
                raise LabRunError("WORKLOAD_CHANGED")
            policy = by_key[call.key]
            answer = context.gateway.execute(
                {
                    "org_id": str(run.org_id),
                    "project_id": str(run.project_id),
                    "purpose": "benchmark",
                    "task_class": case.task_class,
                    "policy": policy.document,
                    "policy_version_id": policy.policy_version_id,
                    "targets": [
                        {"alias": alias, "deployment_id": deployment_id}
                        for alias, deployment_id in call.targets
                    ],
                    "messages": [m.model_dump() for m in case.messages],
                    "max_tokens": case.max_tokens,
                    "stream": case.stream,
                }
            )
            quality = None
            if case.expected is not None and case.scoring_method and answer.status != "refused":
                quality = score(case.scoring_method, case.expected, answer.content)
            row = live_row(call, answer, quality)
            if answer.cost_usd is not None:
                run.spent_usd = Decimal(run.spent_usd) + answer.cost_usd
            run.spent_uncertain = run.spent_uncertain or answer.cost_uncertain
        rows.append(row)
        session.add(_result(run, row))
        run.heartbeat_at = context.clock()
        session.commit()
        context.heartbeat()
    return rows


# --- replay sampling (at creation) -----------------------------------------------------------


def replay_cases(
    session: Session, *, project_id: UUID, start: datetime, end: datetime
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The recorded requests of a window, as features and outcomes (never content)."""
    in_window = and_(
        InferenceRequest.project_id == project_id,
        InferenceRequest.origin == "api",
        InferenceRequest.started_at >= start,
        InferenceRequest.started_at < end,
        InferenceRequest.status != "in_progress",
    )
    total = int(
        session.scalar(select(func.count()).select_from(InferenceRequest).where(in_window)) or 0
    )
    first_byte = (
        select(UpstreamAttempt.first_byte_ms)
        .where(
            UpstreamAttempt.request_id == InferenceRequest.id,
            UpstreamAttempt.outcome == "succeeded",
        )
        .order_by(UpstreamAttempt.ordinal.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = session.execute(
        select(InferenceRequest, RoutingDecision, first_byte.label("first_byte_ms"))
        .join(
            RoutingDecision,
            and_(
                RoutingDecision.project_id == InferenceRequest.project_id,
                RoutingDecision.request_id == InferenceRequest.request_id,
            ),
        )
        .where(in_window)
        .order_by(InferenceRequest.started_at, InferenceRequest.id)
        .limit(MAX_REPLAY_SAMPLES + 1)
    ).all()
    stats = {
        "requests_in_window": total,
        "without_decision": max(0, total - len(rows)),
        "excluded_explicit_alias": 0,
        "inferred_features": 0,
        "truncated": 0,
    }
    if len(rows) > MAX_REPLAY_SAMPLES:
        stats["truncated"] = 1
        rows = rows[:MAX_REPLAY_SAMPLES]
    cases: list[dict[str, Any]] = []
    for request, decision, first_byte_ms in rows:
        explanation = decision.candidate_snapshot or {}
        features = explanation.get("request")
        if decision.reason == "EXPLICIT_ALIAS" or (
            isinstance(features, dict) and features.get("explicit_alias")
        ):
            stats["excluded_explicit_alias"] += 1
            continue
        if isinstance(features, dict):
            input_chars = int(features.get("input_chars", 0))
            roles = sorted(str(role) for role in features.get("roles", ["user"]))
            max_tokens = features.get("max_tokens")
            streaming = bool(features.get("streaming", request.streamed))
            inferred = False
        else:
            tokens = int(explanation.get("estimates", {}).get("input_tokens", {}).get("tokens", 1))
            input_chars, roles, max_tokens, streaming = tokens * 4, ["user"], None, request.streamed
            inferred = True
            stats["inferred_features"] += 1
        cases.append(
            {
                "case_id": request.request_id[:100],
                "task_class": request.task_class,
                "input_chars": input_chars,
                "roles": roles,
                "max_tokens": max_tokens,
                "streaming": streaming,
                "count": 1,
                "inferred": inferred,
                "recorded": {
                    "request_id": request.request_id,
                    "selected_alias": decision.selected_alias,
                    "served_alias": request.served_alias,
                    "served_deployment_id": None
                    if request.served_deployment_id is None
                    else str(request.served_deployment_id),
                    "status": request.status,
                    "error_code": request.error_code,
                    "attempts": request.attempt_count,
                    "fallback": request.served_alias is not None
                    and request.served_alias != decision.selected_alias,
                    "duration_ms": request.duration_ms,
                    "first_byte_ms": first_byte_ms,
                    "cost_usd": None if request.cost_usd is None else str(request.cost_usd),
                    "cost_uncertain": request.cost_uncertain,
                },
            }
        )
    return cases, stats
