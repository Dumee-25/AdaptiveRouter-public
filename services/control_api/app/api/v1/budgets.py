"""Project budgets: daily and monthly spend limits in USD (SPEC.md section 14.2).

A project may have one daily and one monthly budget. Periods are UTC days and UTC
calendar months. A **hard** budget is enforced by the gateway before any upstream
call: each attempt reserves its cost upper bound, atomically, and a request whose
reservation does not fit is refused with ``429 BUDGET_EXCEEDED``. A **soft**
budget never refuses; it is reported, with its alert threshold.

What is shown here for the current period is read from the gateway's ledger:
settled spend (of which ``uncertain_usd`` was charged at an upper bound because
the provider reported no usage) and what attempts still in flight hold. A period
in which nothing has been reserved yet shows the cost recorded for the project
since the period began, which is where the gateway will start counting from.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.api.v1.common import StrictModel
from app.connect import money
from app.errors import COMMON_ERRORS, ApiError, ErrorCode, ErrorResponse, not_found
from app.identity.deps import Auth, Db, Now, authorize_project
from app.identity.rbac import Permission
from app.models import BudgetAccount, BudgetPeriod, CostObservation, Project

router = APIRouter(prefix="/api/v1", tags=["budgets"])

Period = Literal["daily", "monthly"]
Mode = Literal["hard", "soft"]
# A ceiling on what can be typed, not a statement about anyone's spend.
MAX_LIMIT_USD = Decimal("1000000000")
ZERO = Decimal(0)


class BudgetCreate(StrictModel):
    period: Period
    limit_usd: Decimal = Field(gt=0, le=MAX_LIMIT_USD, max_digits=18, decimal_places=8)
    limit_mode: Mode = "hard"
    # Reported as reached once this share of the limit is spent or held.
    alert_threshold_percent: int = Field(default=80, ge=1, le=100)


class BudgetUpdate(StrictModel):
    limit_usd: Decimal | None = Field(
        default=None, gt=0, le=MAX_LIMIT_USD, max_digits=18, decimal_places=8
    )
    limit_mode: Mode | None = None
    alert_threshold_percent: int | None = Field(default=None, ge=1, le=100)


class PeriodStatus(BaseModel):
    period_start: date
    # When the period ends and the counters start again (00:00 UTC).
    resets_at: datetime
    spent_usd: str
    # The part of spent_usd charged at an upper bound (no usage was reported).
    uncertain_usd: str
    # Held by requests still in flight.
    reserved_usd: str
    remaining_usd: str
    used_percent: str
    alert_reached: bool
    exhausted: bool


class BudgetOut(BaseModel):
    id: UUID
    project_id: UUID
    period: Period
    limit_usd: str
    currency: Literal["USD"]
    limit_mode: Mode
    alert_threshold_percent: int
    current: PeriodStatus
    created_at: datetime
    updated_at: datetime


class BudgetList(BaseModel):
    data: list[BudgetOut]


def period_start(period: str, today: date) -> date:
    return today.replace(day=1) if period == "monthly" else today


def _resets_at(period: str, start: date) -> datetime:
    if period == "monthly":
        following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        following = start + timedelta(days=1)
    return datetime(following.year, following.month, following.day, tzinfo=UTC)


def period_status(db: Session, budget: BudgetAccount, now: datetime) -> PeriodStatus:
    """Where a budget's current period stands (also read by Insights alerts)."""
    start = period_start(budget.period, now.date())
    counters = db.get(BudgetPeriod, (budget.id, start))
    if counters is not None:
        spent = Decimal(counters.spent_usd)
        uncertain = Decimal(counters.uncertain_usd)
        reserved = Decimal(counters.reserved_usd)
    else:
        # Nothing reserved yet this period: the gateway will start from this.
        recorded = db.scalar(
            select(func.coalesce(func.sum(CostObservation.amount_usd), 0)).where(
                CostObservation.project_id == budget.project_id,
                CostObservation.observed_at
                >= datetime(start.year, start.month, start.day, tzinfo=UTC),
            )
        )
        spent = Decimal(recorded or 0)
        uncertain = reserved = ZERO
    limit = Decimal(budget.limit_usd)
    used = spent + reserved
    percent = (used / limit * 100).quantize(Decimal("0.01")) if limit else ZERO
    return PeriodStatus(
        period_start=start,
        resets_at=_resets_at(budget.period, start),
        spent_usd=money(spent),
        uncertain_usd=money(uncertain),
        reserved_usd=money(reserved),
        remaining_usd=money(max(ZERO, limit - used)),
        used_percent=money(percent),
        alert_reached=percent >= budget.alert_threshold_percent,
        exhausted=used >= limit,
    )


def _out(db: Db, budget: BudgetAccount, now: datetime) -> BudgetOut:
    return BudgetOut(
        id=budget.id,
        project_id=budget.project_id,
        period=budget.period,
        limit_usd=money(Decimal(budget.limit_usd)),
        currency="USD",
        limit_mode=budget.limit_mode,
        alert_threshold_percent=budget.alert_threshold_percent,
        current=period_status(db, budget, now),
        created_at=budget.created_at,
        updated_at=budget.updated_at,
    )


def _find(db: Db, project: Project, budget_id: UUID) -> BudgetAccount:
    budget = db.scalar(
        select(BudgetAccount).where(
            BudgetAccount.id == budget_id, BudgetAccount.project_id == project.id
        )
    )
    if budget is None:
        raise not_found("budget")
    return budget


def _settings(budget: BudgetAccount) -> dict[str, object]:
    return {
        "period": budget.period,
        "limit_usd": money(Decimal(budget.limit_usd)),
        "limit_mode": budget.limit_mode,
        "alert_threshold_percent": budget.alert_threshold_percent,
    }


@router.get(
    "/projects/{project_id}/budgets",
    response_model=BudgetList,
    summary="The project's budgets and their current period",
    description="At most two (one daily, one monthly), so the list is not paginated.",
    responses=COMMON_ERRORS,
)
def list_budgets(project_id: UUID, auth: Auth, db: Db, now: Now) -> BudgetList:
    project, _ = authorize_project(db, auth, project_id, Permission.BUDGETS_READ)
    rows = db.scalars(
        select(BudgetAccount)
        .where(BudgetAccount.project_id == project.id)
        .order_by(BudgetAccount.period)
    ).all()
    return BudgetList(data=[_out(db, row, now) for row in rows])


@router.post(
    "/projects/{project_id}/budgets",
    status_code=201,
    response_model=BudgetOut,
    summary="Create a budget",
    description="A hard budget applies from the gateway's next request. A budget created "
    "part-way through a period counts what the project already spent in it.",
    responses={
        **COMMON_ERRORS,
        409: {"model": ErrorResponse, "description": "The project has a budget for that period"},
    },
)
def create_budget(project_id: UUID, body: BudgetCreate, auth: Auth, db: Db, now: Now) -> BudgetOut:
    project, _ = authorize_project(db, auth, project_id, Permission.BUDGETS_MANAGE)
    budget = BudgetAccount(
        org_id=project.org_id,
        project_id=project.id,
        period=body.period,
        limit_usd=body.limit_usd,
        currency="USD",
        limit_mode=body.limit_mode,
        alert_threshold_percent=body.alert_threshold_percent,
        created_by=auth.user.id,
        created_at=now,
        updated_at=now,
    )
    db.add(budget)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(
            ErrorCode.CONFLICT, f"The project already has a {body.period} budget."
        ) from exc
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="budget.created",
        subject=f"budget:{budget.id}",
        metadata=_settings(budget),
    )
    db.commit()
    return _out(db, budget, now)


@router.patch(
    "/projects/{project_id}/budgets/{budget_id}",
    response_model=BudgetOut,
    summary="Change a budget",
    description="The period cannot change; delete the budget and create another. A lower "
    "limit applies from the gateway's next request; nothing already spent is undone.",
    responses=COMMON_ERRORS,
)
def update_budget(
    project_id: UUID, budget_id: UUID, body: BudgetUpdate, auth: Auth, db: Db, now: Now
) -> BudgetOut:
    project, _ = authorize_project(db, auth, project_id, Permission.BUDGETS_MANAGE)
    budget = _find(db, project, budget_id)
    before = _settings(budget)
    if body.limit_usd is not None:
        budget.limit_usd = body.limit_usd
    if body.limit_mode is not None:
        budget.limit_mode = body.limit_mode
    if body.alert_threshold_percent is not None:
        budget.alert_threshold_percent = body.alert_threshold_percent
    after = _settings(budget)
    if after != before:
        budget.updated_at = now
        audit.record(
            db,
            org_id=project.org_id,
            project_id=project.id,
            actor=audit.actor_for_user(auth.user.id),
            event="budget.updated",
            subject=f"budget:{budget.id}",
            metadata={"before": before, "after": after},
        )
        db.commit()
    return _out(db, budget, now)


@router.delete(
    "/projects/{project_id}/budgets/{budget_id}",
    status_code=204,
    summary="Delete a budget",
    description="The project's spend is no longer limited for that period. Requests, "
    "attempts and their costs stay recorded.",
    responses=COMMON_ERRORS,
)
def delete_budget(project_id: UUID, budget_id: UUID, auth: Auth, db: Db) -> None:
    project, _ = authorize_project(db, auth, project_id, Permission.BUDGETS_MANAGE)
    budget = _find(db, project, budget_id)
    audit.record(
        db,
        org_id=project.org_id,
        project_id=project.id,
        actor=audit.actor_for_user(auth.user.id),
        event="budget.deleted",
        subject=f"budget:{budget.id}",
        metadata=_settings(budget),
    )
    # The counters go first (the foreign key requires it on every database).
    db.execute(delete(BudgetPeriod).where(BudgetPeriod.budget_id == budget.id))
    db.delete(budget)
    db.commit()
