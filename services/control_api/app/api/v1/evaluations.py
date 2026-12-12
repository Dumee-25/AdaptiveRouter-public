"""Evaluation sets and evaluation runs: the evidence quality gates act on (ADR 0031).

Items are **write-only**. They are sealed to the Lab worker's public key as they
arrive and are never returned by any route: a set shows its metadata, digest and
results, never its examples. A new version replaces them; ``DELETE .../items``
purges them. Results already recorded stay, labelled with the version they measured.

An evaluation run calls each chosen deployment once per item, through the gateway,
so it is billed: it needs ``evaluations.manage`` (owners and administrators),
``confirm_billable: true`` and a ``max_spend_usd`` covering its estimated upper
bound. When it finishes, each deployment's pass rate is stored as a quality-gate
result, and every policy gating on the set judges the deployment by it.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from adaptive_router.snapshots import RoutingSnapshotDocument
from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from tenax_security.lab_data import LabDataSealer

from app import audit
from app.api.v1.common import DEFAULT_LIMIT, Limit, Offset, StrictModel
from app.connect import money
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import (
    Auth,
    Db,
    LabGatewayDep,
    LabSealer,
    Now,
    authorize_org,
    authorize_project,
)
from app.identity.rbac import Permission
from app.lab import evaluations
from app.lab.evaluations import DEFAULT_MAX_OUTPUT_TOKENS, ItemContent, call_bound, targets_in
from app.lab.gateway import LabGatewayUnavailable
from app.lab.scoring import ExpectedAnswerError, check_expected
from app.models import (
    Deployment,
    EvaluationItem,
    EvaluationRun,
    EvaluationRunItem,
    EvaluationSet,
    Project,
    QualityGateResult,
)

router = APIRouter(prefix="/api/v1", tags=["evaluations"])

ScoringMethod = Literal["exact_match", "field_match", "schema_validity"]
RunStatus = Literal["queued", "running", "succeeded", "failed"]
MAX_SPEND_USD = Decimal(1000)


class ItemIn(StrictModel):
    input: str = Field(min_length=1, max_length=evaluations.MAX_INPUT_CHARS)
    # exact_match: a string; field_match: an object of expected field values;
    # schema_validity: {"required": [...], "types": {field: json type}}.
    expected: Any


class ItemsIn(StrictModel):
    # Sent as the system message before every item.
    instructions: str | None = Field(default=None, max_length=8000)
    items: list[ItemIn] = Field(min_length=1, max_length=evaluations.MAX_ITEMS)


class EvaluationSetCreate(ItemsIn):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")
    task_class: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    scoring_method: ScoringMethod
    # Whether the examples were written for testing rather than taken from traffic.
    synthetic: bool
    pass_bar: Decimal | None = Field(default=None, ge=0, le=1, max_digits=6, decimal_places=5)
    min_samples: int | None = Field(default=None, ge=1, le=evaluations.MAX_ITEMS)
    max_output_tokens: int | None = Field(default=None, ge=1, le=4096)


class EvaluationSetOut(BaseModel):
    id: UUID
    project_id: UUID
    name: str
    task_class: str
    version: int
    scoring_method: str
    item_count: int
    synthetic: bool
    pass_bar: str | None
    min_samples: int | None
    max_output_tokens: int
    # SHA-256 of the current version's instructions and items; null for seeded sets.
    content_digest: str | None
    # Whether a run can start: the current version's items are stored (not purged).
    items_available: bool
    items_purged_at: datetime | None
    created_at: datetime
    updated_at: datetime | None


class QualityResultOut(BaseModel):
    deployment_id: UUID
    deployment_name: str | None
    evaluation_set_version: int
    capability_version: int
    sample_count: int
    pass_rate: str
    passed: bool | None
    error_count: int | None
    evaluated_at: datetime
    # "seed": synthetic development fixtures; "lab": measured by an evaluation run.
    source: str
    run_id: UUID | None


class EvaluationSetDetail(EvaluationSetOut):
    results: list[QualityResultOut]


class EvaluationSetList(BaseModel):
    data: list[EvaluationSetOut]
    limit: int
    offset: int
    total: int


class EvaluationRunCreate(StrictModel):
    deployment_ids: list[UUID] = Field(min_length=1, max_length=10)
    confirm_billable: bool = False
    max_spend_usd: Decimal = Field(gt=0, le=MAX_SPEND_USD, max_digits=18, decimal_places=8)


class EvaluationRunOut(BaseModel):
    id: UUID
    project_id: UUID
    evaluation_set_id: UUID
    set_version: int
    status: RunStatus
    label: Literal["live measured"]
    targets: list[dict[str, Any]]
    max_spend_usd: str
    spent_usd: str
    spent_uncertain: bool
    summary: list[dict[str, Any]] | None
    error_code: str | None
    requested_by: UUID | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class EvaluationRunList(BaseModel):
    data: list[EvaluationRunOut]
    limit: int
    offset: int
    total: int


class RunItemOut(BaseModel):
    deployment_id: UUID
    ordinal: int
    outcome: Literal["pass", "fail", "error"]
    error_code: str | None
    # The call's trace in Insights.
    request_id: str | None
    duration_ms: int | None
    cost_usd: str | None


class RunItemList(BaseModel):
    data: list[RunItemOut]
    limit: int
    offset: int
    total: int


# --- helpers --------------------------------------------------------------------------------


def _invalid(message: str) -> ApiError:
    return ApiError(ErrorCode.INVALID_REQUEST, f"Invalid request. {message}")


def _stored_items(db: Session, evaluation_set: EvaluationSet) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(EvaluationItem)
            .where(
                EvaluationItem.evaluation_set_id == evaluation_set.id,
                EvaluationItem.set_version == evaluation_set.version,
            )
        )
        or 0
    )


def _out(db: Session, row: EvaluationSet) -> EvaluationSetOut:
    stored = _stored_items(db, row)
    return EvaluationSetOut(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        task_class=row.task_class,
        version=row.version,
        scoring_method=row.scoring_method,
        item_count=row.item_count,
        synthetic=row.synthetic,
        pass_bar=None if row.pass_bar is None else str(row.pass_bar),
        min_samples=row.min_samples,
        max_output_tokens=row.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS,
        content_digest=row.content_digest,
        items_available=stored > 0 and stored == row.item_count,
        items_purged_at=row.items_purged_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _run_out(run: EvaluationRun) -> EvaluationRunOut:
    return EvaluationRunOut(
        id=run.id,
        project_id=run.project_id,
        evaluation_set_id=run.evaluation_set_id,
        set_version=run.set_version,
        status=run.status,
        label="live measured",
        targets=run.targets,
        max_spend_usd=money(Decimal(run.max_spend_usd)),
        spent_usd=money(Decimal(run.spent_usd)),
        spent_uncertain=run.spent_uncertain,
        summary=run.summary,
        error_code=run.error_code,
        requested_by=run.requested_by,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


def _items(method: str, body: ItemsIn) -> list[ItemContent]:
    items: list[ItemContent] = []
    for index, item in enumerate(body.items):
        try:
            check_expected(method, item.expected)
        except ExpectedAnswerError as exc:
            raise _invalid(f"items[{index}].expected: {exc}") from exc
        items.append(ItemContent(item.input, item.expected))
    return items


def _sealer(sealer: LabDataSealer | None) -> LabDataSealer:
    if sealer is None:
        raise ApiError(
            ErrorCode.UNAVAILABLE, "Evaluation items cannot be stored: Lab data keys are not set."
        )
    return sealer


def _find_set(db: Db, auth: Auth, set_id: UUID, permission: Permission) -> EvaluationSet:
    row = db.get(EvaluationSet, set_id)
    if row is None:
        raise not_found("evaluation set")
    try:
        authorize_org(db, auth, row.org_id, permission)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            raise not_found("evaluation set") from exc
        raise
    return row


def _no_active_run(db: Session, evaluation_set: EvaluationSet) -> None:
    active = db.scalar(
        select(EvaluationRun.id).where(
            EvaluationRun.evaluation_set_id == evaluation_set.id,
            EvaluationRun.status.in_(("queued", "running")),
        )
    )
    if active is not None:
        raise ApiError(ErrorCode.CONFLICT, "A run of this evaluation set is queued or running.")


# --- sets -----------------------------------------------------------------------------------


@router.get(
    "/projects/{project_id}/evaluation-sets",
    response_model=EvaluationSetList,
    summary="Evaluation sets of a project",
    responses=COMMON_ERRORS,
)
def list_sets(
    project_id: UUID, auth: Auth, db: Db, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> EvaluationSetList:
    project, _ = authorize_project(db, auth, project_id, Permission.LAB_READ)
    query = select(EvaluationSet).where(EvaluationSet.project_id == project.id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(EvaluationSet.name).limit(limit).offset(offset)).all()
    return EvaluationSetList(
        data=[_out(db, row) for row in rows], limit=limit, offset=offset, total=total
    )


@router.post(
    "/projects/{project_id}/evaluation-sets",
    status_code=201,
    response_model=EvaluationSetOut,
    summary="Create an evaluation set",
    description="The items are sealed for the Lab worker and are never returned.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "The project has a set of that name"},
    },
)
def create_set(
    project_id: UUID, body: EvaluationSetCreate, auth: Auth, db: Db, now: Now, sealer: LabSealer
) -> EvaluationSetOut:
    project, _ = authorize_project(db, auth, project_id, Permission.EVALUATIONS_MANAGE)
    if body.task_class not in project.task_classes:
        raise _invalid("task_class: not a task class of this project")
    items = _items(body.scoring_method, body)
    lab_sealer = _sealer(sealer)
    row = EvaluationSet(
        org_id=project.org_id,
        project_id=project.id,
        name=body.name,
        task_class=body.task_class,
        version=1,
        scoring_method=body.scoring_method,
        item_count=0,
        synthetic=body.synthetic,
        pass_bar=body.pass_bar,
        min_samples=body.min_samples,
        max_output_tokens=body.max_output_tokens,
        created_at=now,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(
            ErrorCode.CONFLICT, "The project has an evaluation set of that name."
        ) from exc
    evaluations.store_version(
        db, lab_sealer, row, version=1, instructions=body.instructions, items=items, now=now
    )
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="lab.evaluation_set_created",
        subject=f"evaluation_set:{row.id}",
        metadata={
            "name": row.name,
            "task_class": row.task_class,
            "version": row.version,
            "item_count": row.item_count,
            "content_digest": row.content_digest,
            "synthetic": row.synthetic,
        },
    )
    db.commit()
    return _out(db, row)


@router.get(
    "/evaluation-sets/{set_id}",
    response_model=EvaluationSetDetail,
    summary="An evaluation set and its results",
    description="Metadata and quality-gate results, every version. Never the items.",
    responses=COMMON_ERRORS,
)
def get_set(set_id: UUID, auth: Auth, db: Db) -> EvaluationSetDetail:
    row = _find_set(db, auth, set_id, Permission.LAB_READ)
    results = db.execute(
        select(QualityGateResult, Deployment.name)
        .outerjoin(
            Deployment,
            (Deployment.id == QualityGateResult.deployment_id)
            & (Deployment.org_id == QualityGateResult.org_id),
        )
        .where(QualityGateResult.evaluation_set_id == row.id)
        .order_by(
            QualityGateResult.evaluation_set_version.desc(),
            Deployment.name,
            QualityGateResult.capability_version.desc(),
        )
    ).all()
    return EvaluationSetDetail(
        **_out(db, row).model_dump(),
        results=[
            QualityResultOut(
                deployment_id=result.deployment_id,
                deployment_name=name,
                evaluation_set_version=result.evaluation_set_version,
                capability_version=result.capability_version,
                sample_count=result.sample_count,
                pass_rate=str(result.pass_rate),
                passed=result.passed,
                error_count=result.error_count,
                evaluated_at=result.evaluated_at,
                source=result.source,
                run_id=result.run_id,
            )
            for result, name in results
        ],
    )


@router.put(
    "/evaluation-sets/{set_id}/items",
    response_model=EvaluationSetOut,
    summary="Replace the items: a new version",
    description="The version goes up by one and the previous items are deleted. Results "
    "measured on earlier versions stay, but a gate only counts the current version's.",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "A run is active"}},
)
def new_version(
    set_id: UUID, body: ItemsIn, auth: Auth, db: Db, now: Now, sealer: LabSealer
) -> EvaluationSetOut:
    row = _find_set(db, auth, set_id, Permission.EVALUATIONS_MANAGE)
    _no_active_run(db, row)
    items = _items(row.scoring_method, body)
    lab_sealer = _sealer(sealer)
    previous = row.version
    evaluations.store_version(
        db,
        lab_sealer,
        row,
        version=previous + 1,
        instructions=body.instructions,
        items=items,
        now=now,
    )
    audit.record(
        db,
        org_id=row.org_id,
        project_id=row.project_id,
        actor=audit.actor_for_user(auth.user.id),
        event="lab.evaluation_set_versioned",
        subject=f"evaluation_set:{row.id}",
        metadata={
            "previous_version": previous,
            "version": row.version,
            "item_count": row.item_count,
            "content_digest": row.content_digest,
        },
    )
    db.commit()
    return _out(db, row)


@router.delete(
    "/evaluation-sets/{set_id}/items",
    response_model=EvaluationSetOut,
    summary="Purge the items",
    description="Deletes the stored items and instructions now. The set and its recorded "
    "results remain; no run can start until a new version is uploaded.",
    responses={**COMMON_ERRORS, 409: {"model": ErrorResponse, "description": "A run is active"}},
)
def purge_items(set_id: UUID, auth: Auth, db: Db, now: Now) -> EvaluationSetOut:
    row = _find_set(db, auth, set_id, Permission.EVALUATIONS_MANAGE)
    _no_active_run(db, row)
    removed = evaluations.purge_items(db, row, now)
    audit.record(
        db,
        org_id=row.org_id,
        project_id=row.project_id,
        actor=audit.actor_for_user(auth.user.id),
        event="lab.evaluation_items_purged",
        subject=f"evaluation_set:{row.id}",
        metadata={"version": row.version, "items_deleted": removed},
    )
    db.commit()
    return _out(db, row)


# --- runs -----------------------------------------------------------------------------------


@router.post(
    "/evaluation-sets/{set_id}/runs",
    status_code=202,
    response_model=EvaluationRunOut,
    summary="Queue an evaluation run",
    description="Billable: each deployment is called once per item through the gateway. "
    "Each deployment must be served by an alias of the project and be on the operator's "
    "Lab list, and have a declared price, so the run can be bounded.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "No items, or a run is active"},
        503: {"model": ErrorResponse, "description": "Gateway down"},
    },
)
def create_run(
    set_id: UUID,
    body: EvaluationRunCreate,
    auth: Auth,
    db: Db,
    now: Now,
    gateway: LabGatewayDep,
) -> EvaluationRunOut:
    row = _find_set(db, auth, set_id, Permission.EVALUATIONS_MANAGE)
    if not body.confirm_billable:
        raise _invalid("confirm_billable: must be true; an evaluation run calls models")
    if len(set(body.deployment_ids)) != len(body.deployment_ids):
        raise _invalid("deployment_ids: listed twice")
    _no_active_run(db, row)
    stored = db.scalars(
        select(EvaluationItem.input_chars).where(
            EvaluationItem.evaluation_set_id == row.id, EvaluationItem.set_version == row.version
        )
    ).all()
    if not stored or len(stored) != row.item_count:
        raise ApiError(ErrorCode.CONFLICT, "The evaluation set has no stored items to run.")
    project = db.get(Project, row.project_id)
    if project is None:  # pragma: no cover
        raise not_found("evaluation set")
    try:
        answer = gateway.snapshot(
            org_id=row.org_id, project_id=row.project_id, task_classes=[row.task_class]
        )
    except LabGatewayUnavailable as exc:
        raise ApiError(ErrorCode.UNAVAILABLE, "The gateway is unavailable; try again.") from exc
    if not answer.found or answer.snapshot is None:
        raise not_found("evaluation set")
    snapshot = RoutingSnapshotDocument.model_validate(answer.snapshot)
    entries = targets_in(snapshot, body.deployment_ids)
    max_output = row.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS
    bound = Decimal(0)
    targets: list[dict[str, Any]] = []
    for index, deployment_id in enumerate(body.deployment_ids):
        field = f"deployment_ids[{index}]"
        entry = entries.get(deployment_id)
        if entry is None:
            raise _invalid(f"{field}: not served by an active alias of this project")
        if deployment_id not in answer.live_allowed:
            raise _invalid(f"{field}: its host is not on the operator's Lab list")
        for chars in stored:
            call = call_bound(entry, chars, max_output)
            if call is None:
                raise _invalid(f"{field}: no declared price, so the run cannot be bounded")
            bound += call
        targets.append(
            {
                "deployment_id": str(deployment_id),
                "alias": entry.alias,
                "deployment_name": entry.deployment_name,
                "model_id": entry.model_id,
                "capability_version": entry.capability_version,
            }
        )
    if bound > body.max_spend_usd:
        raise _invalid(
            f"max_spend_usd: below this run's estimated upper bound of {money(bound)} USD"
        )
    run = EvaluationRun(
        org_id=row.org_id,
        project_id=row.project_id,
        evaluation_set_id=row.id,
        set_version=row.version,
        status="queued",
        targets=targets,
        max_spend_usd=body.max_spend_usd,
        spent_usd=Decimal(0),
        requested_by=auth.user.id,
        created_at=now,
    )
    db.add(run)
    db.flush()
    audit.record(
        db,
        org_id=row.org_id,
        project_id=row.project_id,
        actor=audit.actor_for_user(auth.user.id),
        event="lab.evaluation_run_requested",
        subject=f"evaluation_run:{run.id}",
        metadata={
            "evaluation_set_id": str(row.id),
            "set_version": row.version,
            "deployment_ids": [str(item) for item in body.deployment_ids],
            "max_spend_usd": money(body.max_spend_usd),
            "estimated_upper_bound_usd": money(bound),
        },
    )
    db.commit()
    return _run_out(run)


@router.get(
    "/evaluation-sets/{set_id}/runs",
    response_model=EvaluationRunList,
    summary="Runs of an evaluation set",
    description="Newest first.",
    responses=COMMON_ERRORS,
)
def list_runs(
    set_id: UUID, auth: Auth, db: Db, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> EvaluationRunList:
    row = _find_set(db, auth, set_id, Permission.LAB_READ)
    query = select(EvaluationRun).where(EvaluationRun.evaluation_set_id == row.id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    runs = db.scalars(
        query.order_by(EvaluationRun.created_at.desc(), EvaluationRun.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return EvaluationRunList(
        data=[_run_out(run) for run in runs], limit=limit, offset=offset, total=total
    )


def _find_run(db: Db, auth: Auth, run_id: UUID) -> EvaluationRun:
    run = db.get(EvaluationRun, run_id)
    if run is None:
        raise not_found("evaluation run")
    try:
        authorize_org(db, auth, run.org_id, Permission.LAB_READ)
    except ApiError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            raise not_found("evaluation run") from exc
        raise
    return run


@router.get(
    "/evaluation-runs/{run_id}",
    response_model=EvaluationRunOut,
    summary="An evaluation run",
    responses=COMMON_ERRORS,
)
def get_run(run_id: UUID, auth: Auth, db: Db) -> EvaluationRunOut:
    return _run_out(_find_run(db, auth, run_id))


@router.get(
    "/evaluation-runs/{run_id}/items",
    response_model=RunItemList,
    summary="How each item fared",
    description="Outcomes only: never the prompt or the answer.",
    responses=COMMON_ERRORS,
)
def list_run_items(
    run_id: UUID, auth: Auth, db: Db, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0
) -> RunItemList:
    run = _find_run(db, auth, run_id)
    query = select(EvaluationRunItem).where(EvaluationRunItem.run_id == run.id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(
        query.order_by(EvaluationRunItem.deployment_id, EvaluationRunItem.ordinal)
        .limit(limit)
        .offset(offset)
    ).all()
    return RunItemList(
        data=[
            RunItemOut(
                deployment_id=item.deployment_id,
                ordinal=item.ordinal,
                outcome=item.outcome,
                error_code=item.error_code,
                request_id=item.request_id,
                duration_ms=item.duration_ms,
                cost_usd=None if item.cost_usd is None else money(Decimal(item.cost_usd)),
            )
            for item in rows
        ],
        limit=limit,
        offset=offset,
        total=total,
    )
