"""Tenax Lab: benchmark runs, their reports and exports, and the playground (ADR 0030).

A benchmark run compares published policies (and baselines derived from the first
of them) over a fixture workload or a window of recorded traffic, from one routing
snapshot the gateway captures when the run is created. Runs are executed by the Lab
worker, never in this process: creating one answers ``202`` with the queued run.

``simulated`` and ``replayed`` runs make no model calls and need ``lab.run``. A
``live`` run calls models through the gateway for every sample, so it needs
``lab.run_live``, ``confirm_billable: true`` and a ``max_spend_usd`` that covers
the run's estimated upper bound, and it may reach only the deployments whose host
the operator put on the Lab list (``LAB_LIVE_ALLOWED_HOSTS``).

The playground makes one live call: the request is routed (or sent to one alias)
under a project policy, and the answer is shown once and kept nowhere.
"""

import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from adaptive_router import decide
from adaptive_router.policies import NAME_PATTERN
from adaptive_router.snapshots import RoutingSnapshotDocument, SnapshotError
from adaptive_router.validation import parse_and_validate
from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.connect import money
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, LabGatewayDep, Now, authorize_org, authorize_project
from app.identity.rbac import Permission
from app.lab import workloads
from app.lab.benchmarks import (
    LABELS,
    Compared,
    baseline,
    baseline_compared,
    candidates_for,
    live_plan,
    published,
)
from app.lab.gateway import LabGateway, LabGatewayUnavailable, SnapshotAnswer
from app.lab.report import export_csv, export_json, plain
from app.lab.runs import replay_cases, run_header
from app.lab.workloads import Sample, routing_request
from app.models import BenchmarkResult, BenchmarkRun, Project, RoutingPolicy, RoutingPolicyVersion

router = APIRouter(prefix="/api/v1", tags=["lab"])

MAX_RESULT_ROWS = 20_000
MAX_LIVE_CALLS = 200
MAX_WINDOW = timedelta(days=31)
MAX_SPEND_USD = Decimal(1000)

Kind = Literal["simulated", "replayed", "live"]
Status = Literal["queued", "running", "succeeded", "failed"]


# --- shapes ---------------------------------------------------------------------------------


class PolicyChoice(StrictModel):
    name: str = Field(pattern=NAME_PATTERN)
    # Omitted: the policy's active version.
    version: int | None = Field(default=None, ge=1)


class BaselineRef(StrictModel):
    strategy: Literal["cheapest", "fastest", "priority", "fixed"]
    # fixed only: the alias every request goes to (one of the reference's pool).
    alias: str | None = Field(default=None, pattern=NAME_PATTERN)


class WorkloadRef(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    version: int = Field(ge=1)


class Window(StrictModel):
    start: datetime
    end: datetime


class BenchmarkCreate(StrictModel):
    kind: Kind
    name: str = Field(min_length=1, max_length=100)
    # simulated and live
    workload: WorkloadRef | None = None
    # replayed: recorded requests with start <= started_at < end
    window: Window | None = None
    policies: list[PolicyChoice] = Field(min_length=1, max_length=4)
    # Derived from the first policy: its pool and hard constraints, another strategy.
    baselines: list[BaselineRef] = Field(default_factory=list, max_length=4)
    # Omitted: chosen at random and recorded, so the run can be repeated.
    seed: int | None = Field(default=None, ge=0, le=2**53)
    repetitions: int = Field(default=1, ge=1, le=20)
    # live only
    confirm_billable: bool = False
    max_spend_usd: Decimal | None = Field(
        default=None, gt=0, le=MAX_SPEND_USD, max_digits=18, decimal_places=8
    )


class Rerun(StrictModel):
    # Required (true) to rerun a live run: it is billed again.
    confirm_billable: bool = False


class ComparedOut(BaseModel):
    key: str
    label: str
    kind: Literal["published", "baseline"]
    name: str
    version: int | None
    policy_version_id: str | None
    document_hash: str
    derived_from: str | None


class WorkloadOut(BaseModel):
    name: str
    version: int
    digest: str
    synthetic: bool
    description: str
    task_classes: list[str]
    cases: int
    samples_per_repetition: int


class WorkloadList(BaseModel):
    data: list[WorkloadOut]
    limit: int
    offset: int
    total: int


class BenchmarkOut(BaseModel):
    id: UUID
    project_id: UUID
    kind: Kind
    # "simulated", "replayed" or "live measured": how its results are known.
    label: str
    status: Status
    name: str
    workload: dict[str, Any] | None
    window: dict[str, str] | None
    seed: int
    repetitions: int
    sample_size: int
    policies: list[ComparedOut]
    snapshot_digest: str
    snapshot_captured_at: str
    max_spend_usd: str | None
    spent_usd: str
    spent_uncertain: bool
    results_digest: str | None
    decisions_digest: str | None
    rerun_of: UUID | None
    error_code: str | None
    requested_by: UUID | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class BenchmarkDetail(BenchmarkOut):
    report: dict[str, Any] | None


class BenchmarkList(BaseModel):
    data: list[BenchmarkOut]
    limit: int
    offset: int
    total: int


class ResultOut(BaseModel):
    policy_key: str
    sample: int
    case_id: str
    repetition: int
    task_class: str
    selected_alias: str | None
    selection_reason: str | None
    outcome: Literal["succeeded", "failed", "rejected", "unknown"]
    error_code: str | None
    served_alias: str | None
    served_deployment_id: str | None
    attempts: int
    fallback: bool
    latency_ms: int | None
    ttfb_ms: int | None
    cost_usd: str | None
    cost_uncertain: bool
    quality_pass: bool | None
    measurement: Literal["simulated", "estimated", "measured"]
    # The ledger row of a live call or of the recorded request: its trace.
    request_id: str | None


class ResultList(BaseModel):
    data: list[ResultOut]
    limit: int
    offset: int
    total: int


class PlaygroundMessage(StrictModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str = Field(min_length=1, max_length=65_536)


class PlaygroundCall(StrictModel):
    task_class: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    # Omitted: the project's default policy.
    policy: str | None = Field(default=None, pattern=NAME_PATTERN)
    # Send to this alias only, under the policy's constraints (a fixed route).
    alias: str | None = Field(default=None, pattern=NAME_PATTERN)
    messages: list[PlaygroundMessage] = Field(min_length=1, max_length=50)
    max_tokens: int | None = Field(default=None, ge=1, le=4096)
    stream: bool = False


class PlaygroundOutcome(BaseModel):
    status: Literal["succeeded", "failed", "refused"]
    code: str | None
    reasons: dict[str, list[str]]
    # The call's trace in Insights (GET /requests/{request_id}).
    request_id: str | None
    served_alias: str | None
    attempts: int
    cost_usd: str | None
    cost_uncertain: bool
    input_tokens: int | None
    output_tokens: int | None
    ttfb_ms: int | None
    duration_ms: int


class PlaygroundResult(BaseModel):
    label: Literal["live measured"]
    policy: dict[str, Any]
    # The decision, as the explanation schema records it (from the captured snapshot).
    decision: dict[str, Any]
    # The deployments Lab may call (the operator's Lab list); others are not candidates.
    considered: list[str]
    outcome: PlaygroundOutcome
    # Shown once: not stored, not logged, not in the ledger.
    content: str | None


# --- helpers --------------------------------------------------------------------------------


def _invalid(message: str) -> ApiError:
    return ApiError(ErrorCode.INVALID_REQUEST, f"Invalid request. {message}")


def _unavailable() -> ApiError:
    return ApiError(ErrorCode.UNAVAILABLE, "The gateway is unavailable; try again.")


def _snapshot(
    gateway: LabGateway, project: Project, task_classes: list[str]
) -> tuple[SnapshotAnswer, RoutingSnapshotDocument]:
    try:
        answer = gateway.snapshot(
            org_id=project.org_id, project_id=project.id, task_classes=task_classes[:32]
        )
    except LabGatewayUnavailable as exc:
        raise _unavailable() from exc
    if not answer.found or answer.snapshot is None:
        raise not_found("project")
    return answer, RoutingSnapshotDocument.model_validate(answer.snapshot)


def _policy_version(
    db: Session, project: Project, ref: PolicyChoice, field: str
) -> tuple[RoutingPolicy, RoutingPolicyVersion]:
    policy = db.scalar(
        select(RoutingPolicy).where(
            RoutingPolicy.project_id == project.id, RoutingPolicy.name == ref.name
        )
    )
    if policy is None:
        raise _invalid(f"{field}.name: no such policy in this project")
    if ref.version is None:
        version = (
            None
            if policy.active_version_id is None
            else db.get(RoutingPolicyVersion, policy.active_version_id)
        )
        if version is None:
            raise _invalid(f"{field}.version: the policy has no active version")
    else:
        version = db.scalar(
            select(RoutingPolicyVersion).where(
                RoutingPolicyVersion.policy_id == policy.id,
                RoutingPolicyVersion.version == ref.version,
            )
        )
        if version is None:
            raise _invalid(f"{field}.version: no such version of the policy")
    return policy, version


def _compared(db: Session, project: Project, body: BenchmarkCreate) -> list[Compared]:
    seen: set[tuple[str, int]] = set()
    out: list[Compared] = []
    for index, ref in enumerate(body.policies):
        policy, version = _policy_version(db, project, ref, f"policies[{index}]")
        if (policy.name, version.version) in seen:
            raise _invalid(f"policies[{index}]: listed twice")
        seen.add((policy.name, version.version))
        out.append(
            published(
                f"p{index + 1}", policy.name, version.version, str(version.id), version.document
            )
        )
    reference = out[0]
    pool = set(reference.document.get("routing", {}).get("allowed_model_aliases", []))
    for index, base in enumerate(body.baselines):
        field = f"baselines[{index}]"
        if (base.strategy == "fixed") != (base.alias is not None):
            raise _invalid(f"{field}.alias: required for fixed, and only for fixed")
        if base.alias is not None and base.alias not in pool:
            raise _invalid(f"{field}.alias: not in the first policy's allowed_model_aliases")
        document = baseline(f"b{index + 1}", reference, base.strategy, base.alias)
        parsed, report = parse_and_validate(document)
        if parsed is None or not report.ok:
            raise _invalid(f"{field}: the derived policy is not valid")
        compared = baseline_compared(
            f"b{index + 1}", reference, base.strategy, base.alias, document
        )
        if any(item.document_hash == compared.document_hash for item in out):
            raise _invalid(f"{field}: the same as a policy already compared")
        out.append(compared)
    return out


def _sample_count(run: BenchmarkRun) -> int:
    per = sum(int(case.get("count", 1)) for case in run.cases or [])
    return per * run.repetitions


def _out(run: BenchmarkRun) -> BenchmarkOut:
    header = run_header(run)
    return BenchmarkOut(
        id=run.id,
        project_id=run.project_id,
        kind=run.kind,
        label=LABELS[run.kind],
        status=run.status,
        name=run.name,
        workload=header["workload"],
        window=header["window"],
        seed=run.seed,
        repetitions=run.repetitions,
        sample_size=_sample_count(run),
        policies=[
            ComparedOut.model_validate({k: v for k, v in item.items() if k not in ("document",)})
            for item in run.policies
        ],
        snapshot_digest=run.snapshot_digest,
        snapshot_captured_at=str(run.snapshot.get("document", {}).get("captured_at", "")),
        max_spend_usd=None if run.max_spend_usd is None else money(Decimal(run.max_spend_usd)),
        spent_usd=money(Decimal(run.spent_usd)),
        spent_uncertain=run.spent_uncertain,
        results_digest=run.results_digest,
        decisions_digest=run.decisions_digest,
        rerun_of=run.rerun_of,
        error_code=run.error_code,
        requested_by=run.requested_by,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


def _find_run(db: Db, auth: Auth, run_id: UUID, permission: Permission) -> BenchmarkRun:
    run = db.get(BenchmarkRun, run_id)
    if run is None:
        raise not_found("benchmark run")
    try:
        authorize_org(db, auth, run.org_id, permission)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            raise not_found("benchmark run") from exc
        raise
    return run


def _live_bound(
    snapshot: RoutingSnapshotDocument,
    compared: list[Compared],
    samples: list[Sample],
    allowed: frozenset[str],
    seed: int,
) -> tuple[Decimal, int]:
    total = Decimal(0)
    calls = 0
    policies = [(item.key, item.parsed()) for item in compared]
    for call in live_plan(snapshot, policies, samples, allowed, seed):
        if call.targets:
            calls += 1
            total += call.bound_usd
    return total, calls


def _check_live(
    auth: Auth, db: Db, project: Project, confirm_billable: bool, max_spend: Decimal | None
) -> Decimal:
    authorize_project(db, auth, project.id, Permission.LAB_RUN_LIVE)
    if not confirm_billable:
        raise _invalid("confirm_billable: must be true; a live run calls models and is billed")
    if max_spend is None:
        raise _invalid("max_spend_usd: required for a live run")
    return max_spend


# --- workloads ------------------------------------------------------------------------------


@router.get(
    "/projects/{project_id}/lab/workloads",
    response_model=WorkloadList,
    summary="Fixture workloads",
    description="The versioned, synthetic workloads a simulated or live run can use.",
    responses=COMMON_ERRORS,
)
def list_workloads(
    project_id: UUID, auth: Auth, db: Db, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> WorkloadList:
    authorize_project(db, auth, project_id, Permission.LAB_READ)
    items = [
        WorkloadOut(
            name=workload.name,
            version=workload.version,
            digest=workload.digest(),
            synthetic=workload.synthetic,
            description=workload.description,
            task_classes=workload.task_classes(),
            cases=len(workload.cases),
            samples_per_repetition=workload.samples_per_repetition(),
        )
        for workload in workloads.catalog().values()
    ]
    return WorkloadList(
        data=items[offset : offset + limit], limit=limit, offset=offset, total=len(items)
    )


# --- benchmark runs -------------------------------------------------------------------------


@router.post(
    "/projects/{project_id}/lab/benchmarks",
    status_code=202,
    response_model=BenchmarkOut,
    summary="Queue a benchmark run",
    description="Captures the project's routing snapshot now and queues the run for the "
    "Lab worker. A live run needs `lab.run_live`, `confirm_billable: true` and a "
    "`max_spend_usd` covering its estimated upper bound.",
    responses={**COMMON_ERRORS, 503: {"model": ErrorResponse, "description": "Gateway down"}},
)
def create_benchmark(
    project_id: UUID, body: BenchmarkCreate, auth: Auth, db: Db, now: Now, gateway: LabGatewayDep
) -> BenchmarkOut:
    project, _ = authorize_project(db, auth, project_id, Permission.LAB_RUN)
    max_spend: Decimal | None = None
    if body.kind == "live":
        max_spend = _check_live(auth, db, project, body.confirm_billable, body.max_spend_usd)
    elif body.max_spend_usd is not None or body.confirm_billable:
        raise _invalid("max_spend_usd: only for live runs")

    workload: workloads.Workload | None = None
    cases: list[dict[str, Any]]
    replay_stats: dict[str, int] | None = None
    if body.kind == "replayed":
        if body.window is None or body.workload is not None:
            raise _invalid("window: required for a replayed run, and workload not allowed")
        if body.repetitions != 1:
            raise _invalid("repetitions: a replayed run has exactly one")
        start, end = body.window.start, body.window.end
        if start.tzinfo is None or end.tzinfo is None:
            raise _invalid("window: start and end need a time zone")
        if not start < end <= now or end - start > MAX_WINDOW:
            raise _invalid("window: start before end, end not in the future, at most 31 days")
        cases, replay_stats = replay_cases(db, project_id=project.id, start=start, end=end)
        if not cases:
            raise _invalid("window: no recorded routed requests in it")
        task_classes = sorted({str(case["task_class"]) for case in cases})
    else:
        if body.workload is None or body.window is not None:
            raise _invalid("workload: required for this kind, and window not allowed")
        workload = workloads.find(body.workload.name, body.workload.version)
        if workload is None:
            raise _invalid("workload: no such workload version")
        cases = workloads.workload_cases(workload)
        task_classes = workload.task_classes()

    compared = _compared(db, project, body)
    samples = workloads.expand(cases, body.repetitions)
    if len(samples) * len(compared) > MAX_RESULT_ROWS:
        raise _invalid(f"repetitions: a run holds at most {MAX_RESULT_ROWS} results")

    seed = body.seed if body.seed is not None else secrets.randbelow(2**31)
    answer, snapshot = _snapshot(gateway, project, task_classes)
    allowed = frozenset(str(item) for item in answer.live_allowed)
    if body.kind == "live":
        if not allowed:
            raise _invalid("kind: no deployment of this project is on the operator's Lab list")
        bound, calls = _live_bound(snapshot, compared, samples, allowed, seed)
        if calls > MAX_LIVE_CALLS:
            raise _invalid(f"repetitions: a live run makes at most {MAX_LIVE_CALLS} calls")
        if max_spend is not None and bound > max_spend:
            raise _invalid(
                f"max_spend_usd: below this run's estimated upper bound of {money(bound)} USD"
            )

    frozen: dict[str, Any] = {
        "document": snapshot.model_dump(mode="json"),
        "live_allowed_deployment_ids": sorted(allowed),
    }
    if replay_stats is not None:
        frozen["replay"] = replay_stats
    run = BenchmarkRun(
        org_id=project.org_id,
        project_id=project.id,
        kind=body.kind,
        status="queued",
        name=body.name,
        workload_name=workload.name if workload else None,
        workload_version=workload.version if workload else None,
        workload_digest=workload.digest() if workload else None,
        window_start=body.window.start if body.window else None,
        window_end=body.window.end if body.window else None,
        seed=seed,
        repetitions=body.repetitions,
        policies=[item.to_json() for item in compared],
        snapshot=frozen,
        snapshot_digest=snapshot.digest(),
        cases=cases,
        max_spend_usd=max_spend,
        spent_usd=Decimal(0),
        requested_by=auth.user.id,
        created_at=now,
    )
    db.add(run)
    db.flush()
    _audit_requested(db, auth, run)
    db.commit()
    return _out(run)


def _audit_requested(db: Session, auth: Auth, run: BenchmarkRun) -> None:
    audit.record(
        db,
        org_id=run.org_id,
        project_id=run.project_id,
        actor=audit.actor_for_user(auth.user.id),
        event="lab.benchmark_requested",
        subject=f"benchmark_run:{run.id}",
        metadata={
            "kind": run.kind,
            "policies": [
                {"key": item["key"], "policy_version_id": item.get("policy_version_id")}
                for item in run.policies
            ],
            "snapshot_digest": run.snapshot_digest,
            "max_spend_usd": None if run.max_spend_usd is None else money(run.max_spend_usd),
            "rerun_of": None if run.rerun_of is None else str(run.rerun_of),
        },
    )


@router.get(
    "/projects/{project_id}/lab/benchmarks",
    response_model=BenchmarkList,
    summary="Benchmark runs of a project",
    description="Newest first.",
    responses=COMMON_ERRORS,
)
def list_benchmarks(
    project_id: UUID,
    auth: Auth,
    db: Db,
    kind: Kind | None = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> BenchmarkList:
    project, _ = authorize_project(db, auth, project_id, Permission.LAB_READ)
    query = select(BenchmarkRun).where(BenchmarkRun.project_id == project.id)
    if kind is not None:
        query = query.where(BenchmarkRun.kind == kind)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(
        query.order_by(BenchmarkRun.created_at.desc(), BenchmarkRun.id).limit(limit).offset(offset)
    ).all()
    return BenchmarkList(data=[_out(row) for row in rows], limit=limit, offset=offset, total=total)


@router.get(
    "/lab/benchmarks/{run_id}",
    response_model=BenchmarkDetail,
    summary="A benchmark run and its report",
    responses=COMMON_ERRORS,
)
def get_benchmark(run_id: UUID, auth: Auth, db: Db) -> BenchmarkDetail:
    run = _find_run(db, auth, run_id, Permission.LAB_READ)
    return BenchmarkDetail(**_out(run).model_dump(), report=run.report)


def _rows(db: Session, run: BenchmarkRun) -> list[BenchmarkResult]:
    return list(
        db.scalars(
            select(BenchmarkResult)
            .where(BenchmarkResult.run_id == run.id)
            .order_by(BenchmarkResult.policy_key, BenchmarkResult.sample)
        )
    )


def _row_dict(row: BenchmarkResult) -> dict[str, Any]:
    return plain({column: getattr(row, column) for column in ResultOut.model_fields})


@router.get(
    "/lab/benchmarks/{run_id}/results",
    response_model=ResultList,
    summary="A benchmark run's result rows",
    description="One row per sample and policy, ordered by policy then sample.",
    responses=COMMON_ERRORS,
)
def list_results(
    run_id: UUID,
    auth: Auth,
    db: Db,
    policy_key: str | None = Query(default=None, max_length=40),
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> ResultList:
    run = _find_run(db, auth, run_id, Permission.LAB_READ)
    query = select(BenchmarkResult).where(BenchmarkResult.run_id == run.id)
    if policy_key is not None:
        query = query.where(BenchmarkResult.policy_key == policy_key)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(
        query.order_by(BenchmarkResult.policy_key, BenchmarkResult.sample)
        .limit(limit)
        .offset(offset)
    ).all()
    return ResultList(
        data=[ResultOut.model_validate(_row_dict(row)) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.get(
    "/lab/benchmarks/{run_id}/export",
    summary="Export a benchmark run",
    description="`format=json`: the run, its report and every result row. `format=csv`: "
    "the result rows, each labelled with how it was obtained.",
    responses={
        **COMMON_ERRORS,
        200: {"content": {"application/json": {}, "text/csv": {}}, "description": "The export"},
        409: {"model": ErrorResponse, "description": "The run has not finished"},
    },
)
def export_benchmark(
    run_id: UUID, auth: Auth, db: Db, format: Literal["json", "csv"] = "json"
) -> Response:
    run = _find_run(db, auth, run_id, Permission.LAB_READ)
    if run.status not in ("succeeded", "failed"):
        raise ApiError(ErrorCode.CONFLICT, "The run has not finished.")
    rows = [_row_dict(row) for row in _rows(db, run)]
    filename = f"tenax-lab-{run.kind}-{run.id}.{format}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    if format == "csv":
        return Response(export_csv(run.kind, rows), media_type="text/csv", headers=headers)
    header = {
        **_out(run).model_dump(mode="json"),
        "report": run.report,
        "policy_documents": {item["key"]: item["document"] for item in run.policies},
    }
    return Response(export_json(header, rows), media_type="application/json", headers=headers)


@router.post(
    "/lab/benchmarks/{run_id}/rerun",
    status_code=202,
    response_model=BenchmarkOut,
    summary="Run a benchmark again with the same inputs",
    description="Same snapshot, policies, samples and seed. A simulated or replayed rerun "
    "gives the same results digest; a live rerun gives the same decisions and is billed "
    "again.",
    responses=COMMON_ERRORS,
)
def rerun_benchmark(run_id: UUID, body: Rerun, auth: Auth, db: Db, now: Now) -> BenchmarkOut:
    original = _find_run(db, auth, run_id, Permission.LAB_RUN)
    project = db.get(Project, original.project_id)
    if project is None:  # pragma: no cover - the foreign key prevents it
        raise not_found("benchmark run")
    if original.kind == "live":
        _check_live(auth, db, project, body.confirm_billable, original.max_spend_usd)
    elif body.confirm_billable:
        raise _invalid("confirm_billable: only for live runs")
    run = BenchmarkRun(
        org_id=original.org_id,
        project_id=original.project_id,
        kind=original.kind,
        status="queued",
        name=original.name,
        workload_name=original.workload_name,
        workload_version=original.workload_version,
        workload_digest=original.workload_digest,
        window_start=original.window_start,
        window_end=original.window_end,
        seed=original.seed,
        repetitions=original.repetitions,
        policies=original.policies,
        snapshot=original.snapshot,
        snapshot_digest=original.snapshot_digest,
        cases=original.cases,
        max_spend_usd=original.max_spend_usd,
        spent_usd=Decimal(0),
        rerun_of=original.id,
        requested_by=auth.user.id,
        created_at=now,
    )
    db.add(run)
    db.flush()
    _audit_requested(db, auth, run)
    db.commit()
    return _out(run)


# --- playground -----------------------------------------------------------------------------


def _playground_policy(
    db: Session, project: Project, name: str | None
) -> tuple[RoutingPolicy, RoutingPolicyVersion]:
    if name is not None:
        return _policy_version(db, project, PolicyChoice(name=name), "policy")
    if project.default_policy_id is None:
        raise _invalid("policy: the project has no default policy; name one")
    policy = db.get(RoutingPolicy, project.default_policy_id)
    if policy is None:  # pragma: no cover
        raise _invalid("policy: the project has no default policy; name one")
    return _policy_version(db, project, PolicyChoice(name=policy.name), "policy")


@router.post(
    "/projects/{project_id}/lab/playground",
    response_model=PlaygroundResult,
    summary="Try one request",
    description="Routes the messages under a project policy (or to one alias, under that "
    "policy's constraints) from a snapshot captured now, and makes the call through the "
    "gateway. The call is billed and recorded in the ledger (origin `lab`); the answer is "
    "returned once and stored nowhere.",
    responses={**COMMON_ERRORS, 503: {"model": ErrorResponse, "description": "Gateway down"}},
)
def playground(
    project_id: UUID, body: PlaygroundCall, auth: Auth, db: Db, gateway: LabGatewayDep
) -> PlaygroundResult:
    project, _ = authorize_project(db, auth, project_id, Permission.LAB_RUN)
    policy, version = _playground_policy(db, project, body.policy)
    reference = published("p1", policy.name, version.version, str(version.id), version.document)
    document = reference.document
    policy_version_id: str | None = str(version.id)
    if body.alias is not None:
        pool = set(document.get("routing", {}).get("allowed_model_aliases", []))
        if body.alias not in pool:
            raise _invalid("alias: not in the policy's allowed_model_aliases")
        document = baseline("p1", reference, "fixed", body.alias)
        policy_version_id = None
    parsed, report = parse_and_validate(document)
    if parsed is None or not report.ok:  # pragma: no cover - published versions are valid
        raise _invalid("policy: not a valid document")

    answer, snapshot = _snapshot(gateway, project, [body.task_class])
    allowed = frozenset(str(item) for item in answer.live_allowed)
    candidates = candidates_for(snapshot, allowed)
    features = {
        "task_class": body.task_class,
        "input_chars": sum(len(message.content) for message in body.messages),
        "roles": sorted({message.role for message in body.messages}),
        "max_tokens": body.max_tokens,
        "streaming": body.stream,
    }
    try:
        decision = decide(
            snapshot.inputs(
                routing_request(features, now=snapshot.captured_at),
                parsed,
                candidates=candidates,
                apply_budget=False,
            )
        )
    except SnapshotError as exc:  # pragma: no cover - the snapshot holds this task class
        raise _invalid("task_class: not a task class of this project") from exc
    policy_out = {
        "name": policy.name,
        "version": version.version,
        "policy_version_id": policy_version_id,
        "alias": body.alias,
    }
    explanation = decision.to_dict(policy_version=version.version)
    if decision.selected is None:
        return PlaygroundResult(
            label="live measured",
            policy=policy_out,
            decision=explanation,
            considered=sorted(candidates),
            outcome=PlaygroundOutcome(
                status="refused",
                code="NO_ELIGIBLE_DEPLOYMENT",
                reasons={c.alias: list(c.reasons) for c in decision.candidates if not c.eligible},
                request_id=None,
                served_alias=None,
                attempts=0,
                cost_usd=None,
                cost_uncertain=False,
                input_tokens=None,
                output_tokens=None,
                ttfb_ms=None,
                duration_ms=0,
            ),
            content=None,
        )
    width = (
        parsed.reliability.max_total_attempts
        if parsed.reliability.fallback_before_first_byte
        else 1
    )
    targets = []
    for alias in decision.ranking[: min(width, 10)]:
        entry = snapshot.deployment(alias)
        if entry is not None and entry.deployment_id is not None:
            targets.append({"alias": alias, "deployment_id": entry.deployment_id})
    try:
        reply = gateway.execute(
            {
                "org_id": str(project.org_id),
                "project_id": str(project.id),
                "purpose": "playground",
                "task_class": body.task_class,
                "policy": document,
                "policy_version_id": policy_version_id,
                "targets": targets,
                "messages": [message.model_dump() for message in body.messages],
                "max_tokens": body.max_tokens,
                "stream": body.stream,
            }
        )
    except LabGatewayUnavailable as exc:
        raise _unavailable() from exc
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="lab.playground_called",
        subject=f"project:{project.id}",
        metadata={
            "policy": policy.name,
            "policy_version": version.version,
            "alias": body.alias,
            "status": reply.status,
            "request_id": reply.request_id,
            "cost_usd": None if reply.cost_usd is None else money(reply.cost_usd),
        },
    )
    db.commit()
    return PlaygroundResult(
        label="live measured",
        policy=policy_out,
        decision=explanation,
        considered=sorted(candidates),
        outcome=PlaygroundOutcome(
            status=reply.status,
            code=reply.code,
            reasons=reply.reasons,
            request_id=reply.request_id,
            served_alias=reply.served_alias,
            attempts=reply.attempts,
            cost_usd=None if reply.cost_usd is None else money(reply.cost_usd),
            cost_uncertain=reply.cost_uncertain,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            ttfb_ms=reply.ttfb_ms,
            duration_ms=reply.duration_ms,
        ),
        content=reply.content,
    )
