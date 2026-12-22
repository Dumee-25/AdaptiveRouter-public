"""Policy canaries: a candidate version on a share of real requests (ADR 0046).

A canary compares two *published* versions of one policy. The gateway assigns each
routed request to an arm by hash and writes the arm in the ledger; everything here
is computed from those rows, so the numbers a person sees, the numbers the guardrails
act on and the numbers behind a promotion are the same query.

What a canary can show is what the ledger holds: failures, latency and cost. Real
requests carry no label, so it says nothing about answer quality; that is what
Tenax Lab's labelled comparisons are for.

The guardrails are checked by the Lab worker (``app.lab.worker``), never on the
request path. A breach ends the canary (``rolled_back``), after which the gateway's
next request reads no running canary and serves the baseline. If nobody checks, the
gateway stops serving the candidate by itself (``GUARDRAIL_MAX_AGE_SECONDS``).

Functions work inside the caller's transaction and do not commit, except
``check_running``, which is the worker's loop body.
"""

import logging
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from adaptive_router import GUARDRAIL_MAX_AGE_SECONDS, Issue, loosened_constraints
from adaptive_router.statistics import CONFIDENCE_LEVEL, independent_difference, wilson_interval
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import audit, policies
from app.connect import money
from app.insights.common import EMPTY, as_money, percentiles, utc
from app.models import InferenceRequest, PolicyCanary, Project, RoutingPolicy, RoutingPolicyVersion

logger = logging.getLogger("tenax.control_api.canaries")

R = InferenceRequest
WATCH_ACTOR = "system:canary-watch"

# Below this many finished requests in either arm, no failure rate is judged.
MIN_FAILURE_SAMPLES = 10
# By definition 5% of the baseline's requests are slower than its p95.
P95_TAIL = 0.05
FINISHED = ("succeeded", "failed", "rejected", "interrupted")

Breach = Literal["FAILURE_RATE", "LATENCY_P95", "MEAN_COST"]
State = Literal["collecting", "within_guardrails", "breached"]


class CanaryError(Exception):
    """A canary operation that cannot be done in the current state."""


class CanaryNotAllowed(CanaryError):
    """The candidate loosens a hard constraint, so it may not run as a canary."""

    def __init__(self, issues: tuple[Issue, ...]) -> None:
        super().__init__("; ".join(f"{issue.path}: {issue.message}" for issue in issues))
        self.issues = issues


class Guardrails(BaseModel):
    """When a canary is rolled back. Every limit compares the candidate with the baseline."""

    model_config = ConfigDict(extra="forbid")

    min_samples: int = Field(
        default=50,
        ge=MIN_FAILURE_SAMPLES,
        le=10_000,
        description="Finished requests each arm needs before latency and cost are judged, "
        "and before the canary may be promoted",
    )
    max_failure_rate_increase: Decimal = Field(
        default=Decimal("0.02"),
        ge=0,
        le=1,
        decimal_places=4,
        description="Rolled back when the candidate's failure rate is higher by more than this "
        "and the 95% interval of the difference is above zero",
    )
    max_latency_p95_ratio: Decimal | None = Field(
        default=Decimal("1.5"),
        ge=1,
        le=100,
        decimal_places=2,
        description="Rolled back when clearly more than 5% of the candidate's requests take "
        "longer than this many times the baseline's p95. Null: not judged",
    )
    max_mean_cost_ratio: Decimal | None = Field(
        default=Decimal("2"),
        ge=1,
        le=1000,
        decimal_places=2,
        description="Rolled back when the candidate's mean cost per request exceeds this many "
        "times the baseline's. Null: not judged",
    )


class RateInterval(BaseModel):
    lower: float
    upper: float


class ArmReport(BaseModel):
    """One arm's finished requests in the current stage."""

    finished: int
    succeeded: int
    failed: int = Field(description="Finished without succeeding, refusals included")
    failure_rate: float | None
    failure_rate_interval: RateInterval = Field(description="95% Wilson interval")
    # Error code -> requests, so a failure can be followed up in Insights.
    failures_by_code: dict[str, int]
    # Not judged: cancelled by the caller, or still running.
    cancelled: int
    in_progress: int
    latency_samples: int
    latency_p50_ms: int | None
    latency_p95_ms: int | None
    costed: int
    mean_cost_usd: str | None
    # Requests whose cost is an upper bound, not a reported cost.
    uncertain_costs: int


class Comparison(BaseModel):
    """The two arms, what differs and what the guardrails say of it."""

    evaluated_at: datetime
    stage_started_at: datetime
    confidence: float
    state: State
    breaches: list[Breach]
    baseline: ArmReport
    candidate: ArmReport
    failure_rate_difference: float | None = Field(description="Candidate minus baseline")
    failure_rate_difference_interval: RateInterval | None
    # Of the candidate's successful requests, the share slower than the latency limit.
    slower_than_limit_share: float | None
    slower_than_limit_interval: RateInterval | None
    latency_limit_ms: int | None
    mean_cost_ratio: float | None


# --- the comparison -------------------------------------------------------------------------


def _in_stage(canary: PolicyCanary) -> list[sa.ColumnElement[bool]]:
    return [
        R.canary_id == canary.id,
        R.project_id == canary.project_id,
        R.started_at >= canary.stage_started_at,
    ]


class _Arm:
    """The ledger's sums for one arm, before they are shaped for a reader."""

    def __init__(self) -> None:
        self.statuses: Counter[str] = Counter()
        self.failures: Counter[str] = Counter()
        self.cost = Decimal(0)
        self.costed = 0
        self.uncertain = 0

    @property
    def finished(self) -> int:
        return sum(self.statuses[status] for status in FINISHED)

    @property
    def failed(self) -> int:
        return self.finished - self.statuses["succeeded"]

    @property
    def mean_cost(self) -> Decimal | None:
        return None if not self.costed else self.cost / self.costed


def _interval(rate: float, samples: int) -> RateInterval:
    return RateInterval(**wilson_interval(rate, samples).to_dict())


def compare(db: Session, canary: PolicyCanary, now: datetime) -> Comparison:
    """Both arms of the canary's current stage, from the ledger."""
    guardrails = Guardrails.model_validate(canary.guardrails)
    where = _in_stage(canary)
    arms = {"baseline": _Arm(), "candidate": _Arm()}
    for arm, status, code, count, cost, costed, uncertain in db.execute(
        sa.select(
            R.canary_arm,
            R.status,
            R.error_code,
            sa.func.count(),
            sa.func.sum(R.cost_usd),
            sa.func.count(R.cost_usd),
            sa.func.sum(sa.case((R.cost_uncertain.is_(True), 1), else_=0)),
        )
        .where(*where)
        .group_by(R.canary_arm, R.status, R.error_code)
    ):
        tally = arms[str(arm)]
        tally.statuses[status] += int(count)
        if status in FINISHED:
            if status != "succeeded":
                tally.failures[code or status.upper()] += int(count)
            tally.cost += as_money(cost)
            tally.costed += int(costed)
            tally.uncertain += int(uncertain or 0)

    timed = [*where, R.status == "succeeded", R.duration_ms.is_not(None)]
    columns: list[Any] = [R.canary_arm, R.duration_ms]
    latency = percentiles(db, sa.select(*columns).where(*timed))

    baseline, candidate = arms["baseline"], arms["candidate"]
    breaches: list[Breach] = []
    difference = independent_difference(
        baseline.failed, baseline.finished, candidate.failed, candidate.finished
    )
    if (
        difference is not None
        and min(baseline.finished, candidate.finished) >= MIN_FAILURE_SAMPLES
        and difference.interval.lower > 0
        and difference.difference > float(guardrails.max_failure_rate_increase)
    ):
        breaches.append("FAILURE_RATE")

    enough = min(baseline.finished, candidate.finished) >= guardrails.min_samples
    base_latency = latency.get(("baseline",), EMPTY)
    candidate_latency = latency.get(("candidate",), EMPTY)
    limit_ms: int | None = None
    slower: float | None = None
    slower_interval: RateInterval | None = None
    if guardrails.max_latency_p95_ratio is not None and base_latency.p95 is not None:
        limit_ms = int(base_latency.p95 * guardrails.max_latency_p95_ratio)
        if candidate_latency.samples:
            over = (
                db.scalar(
                    sa.select(sa.func.count(R.id)).where(
                        *timed, R.canary_arm == "candidate", R.duration_ms > limit_ms
                    )
                )
                or 0
            )
            slower = over / candidate_latency.samples
            slower_interval = _interval(slower, candidate_latency.samples)
            measured = min(base_latency.samples, candidate_latency.samples)
            if measured >= guardrails.min_samples and slower_interval.lower > P95_TAIL:
                breaches.append("LATENCY_P95")

    ratio: Decimal | None = None
    base_cost, candidate_cost = baseline.mean_cost, candidate.mean_cost
    if base_cost is not None and candidate_cost is not None and base_cost > 0:
        ratio = candidate_cost / base_cost
        if (
            guardrails.max_mean_cost_ratio is not None
            and min(baseline.costed, candidate.costed) >= guardrails.min_samples
            and ratio > guardrails.max_mean_cost_ratio
        ):
            breaches.append("MEAN_COST")

    def report(tally: _Arm, timing: Any) -> ArmReport:
        rate = tally.failed / tally.finished if tally.finished else None
        mean = tally.mean_cost
        return ArmReport(
            finished=tally.finished,
            succeeded=tally.statuses["succeeded"],
            failed=tally.failed,
            failure_rate=None if rate is None else round(rate, 6),
            failure_rate_interval=_interval(rate or 0.0, tally.finished),
            failures_by_code=dict(sorted(tally.failures.items())),
            cancelled=tally.statuses["cancelled"],
            in_progress=tally.statuses["in_progress"],
            latency_samples=timing.samples,
            latency_p50_ms=timing.p50,
            latency_p95_ms=timing.p95,
            costed=tally.costed,
            mean_cost_usd=None if mean is None else money(as_money(mean)),
            uncertain_costs=tally.uncertain,
        )

    state: State = "breached" if breaches else "within_guardrails" if enough else "collecting"
    return Comparison(
        evaluated_at=now,
        stage_started_at=utc(canary.stage_started_at),
        confidence=CONFIDENCE_LEVEL,
        state=state,
        breaches=breaches,
        baseline=report(baseline, base_latency),
        candidate=report(candidate, candidate_latency),
        failure_rate_difference=None if difference is None else round(difference.difference, 6),
        failure_rate_difference_interval=None
        if difference is None
        else RateInterval(**difference.interval.to_dict()),
        slower_than_limit_share=None if slower is None else round(slower, 6),
        slower_than_limit_interval=slower_interval,
        latency_limit_ms=limit_ms,
        mean_cost_ratio=None if ratio is None else round(float(ratio), 4),
    )


# --- lifecycle --------------------------------------------------------------------------------


def is_watched(canary: PolicyCanary, now: datetime) -> bool:
    """Whether the guardrails were checked recently enough for the candidate to be served."""
    if canary.checked_at is None:
        return False
    return utc(now) - utc(canary.checked_at) < timedelta(seconds=GUARDRAIL_MAX_AGE_SECONDS)


def _audit(
    db: Session, canary: PolicyCanary, *, actor: str, event: str, subject: str, **metadata: Any
) -> None:
    audit.record(
        db,
        org_id=canary.org_id,
        project_id=canary.project_id,
        actor=actor,
        event=event,
        subject=subject,
        metadata={"canary_id": str(canary.id), "percent": canary.percent, **metadata},
    )


def _locked_running(db: Session, project: Project, canary_id: UUID) -> PolicyCanary | None:
    """The canary, locked and re-read, so a rollback and a promotion cannot both happen."""
    canary = db.scalar(
        sa.select(PolicyCanary)
        .where(PolicyCanary.id == canary_id, PolicyCanary.project_id == project.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if canary is not None and canary.status != "running":
        raise CanaryError(f"the canary has already ended ({canary.status})")
    return canary


def start(
    db: Session,
    *,
    project: Project,
    policy: RoutingPolicy,
    candidate: RoutingPolicyVersion,
    percent: int,
    guardrails: Guardrails,
    actor: str,
    now: datetime,
) -> PolicyCanary:
    if policy.active_version_id is None:
        raise CanaryError(f"policy {policy.name!r} has no active version to compare with")
    if policy.active_version_id == candidate.id:
        raise CanaryError(f"version {candidate.version} is already the active version")
    running = db.scalar(
        sa.select(PolicyCanary.id).where(
            PolicyCanary.policy_id == policy.id, PolicyCanary.status == "running"
        )
    )
    if running is not None:
        raise CanaryError(f"policy {policy.name!r} already has a running canary")
    baseline = db.get(RoutingPolicyVersion, policy.active_version_id)
    if baseline is None:  # the foreign key makes this unreachable
        raise CanaryError(f"policy {policy.name!r} has no active version to compare with")
    issues = loosened_constraints(
        policies.parsed_document(baseline), policies.parsed_document(candidate)
    )
    if issues:
        raise CanaryNotAllowed(issues)
    canary = PolicyCanary(
        org_id=project.org_id,
        project_id=project.id,
        policy_id=policy.id,
        baseline_version_id=baseline.id,
        candidate_version_id=candidate.id,
        percent=percent,
        guardrails=guardrails.model_dump(mode="json"),
        status="running",
        stage_started_at=now,
        started_by=actor,
        created_at=now,
    )
    db.add(canary)
    db.flush()
    _audit(
        db,
        canary,
        actor=actor,
        event="canary.started",
        subject=policy.name,
        baseline_version=baseline.version,
        candidate_version=candidate.version,
        guardrails=canary.guardrails,
    )
    return canary


def change_percent(
    db: Session,
    *,
    project: Project,
    policy: RoutingPolicy,
    canary_id: UUID,
    percent: int,
    actor: str,
    now: datetime,
) -> PolicyCanary | None:
    canary = _locked_running(db, project, canary_id)
    if canary is None or canary.percent == percent:
        return canary
    previous, canary.percent = canary.percent, percent
    canary.stage_started_at = now
    canary.evaluation = None
    db.flush()
    _audit(
        db,
        canary,
        actor=actor,
        event="canary.percent_changed",
        subject=policy.name,
        previous_percent=previous,
    )
    return canary


def _end(
    canary: PolicyCanary, *, status: str, reason: str, actor: str, now: datetime
) -> PolicyCanary:
    canary.status = status
    canary.end_reason = reason
    canary.ended_by = actor
    canary.ended_at = now
    return canary


def stop(
    db: Session,
    *,
    project: Project,
    policy: RoutingPolicy,
    canary_id: UUID,
    actor: str,
    now: datetime,
) -> PolicyCanary | None:
    canary = _locked_running(db, project, canary_id)
    if canary is None:
        return None
    canary.evaluation = compare(db, canary, now).model_dump(mode="json")
    _end(canary, status="stopped", reason="STOPPED", actor=actor, now=now)
    db.flush()
    _audit(db, canary, actor=actor, event="canary.stopped", subject=policy.name, reason="STOPPED")
    return canary


def promote(
    db: Session,
    *,
    project: Project,
    policy: RoutingPolicy,
    canary_id: UUID,
    accept_insufficient_evidence: bool,
    actor: str,
    now: datetime,
) -> PolicyCanary | None:
    """Activate the candidate. Refused on a breach, and by default on too little evidence."""
    canary = _locked_running(db, project, canary_id)
    if canary is None:
        return None
    if policy.active_version_id != canary.baseline_version_id:
        raise CanaryError("the policy's active version changed since the canary started")
    comparison = compare(db, canary, now)
    if comparison.state == "breached":
        raise CanaryError("a guardrail is breached: " + ", ".join(comparison.breaches))
    if comparison.state == "collecting" and not accept_insufficient_evidence:
        needed = Guardrails.model_validate(canary.guardrails).min_samples
        raise CanaryError(
            f"not enough evidence: each arm needs {needed} finished requests, and there are "
            f"{comparison.baseline.finished} (baseline) and {comparison.candidate.finished} "
            "(candidate); set accept_insufficient_evidence to promote anyway"
        )
    candidate = db.get(RoutingPolicyVersion, canary.candidate_version_id)
    if candidate is None:  # the foreign key makes this unreachable
        raise CanaryError("the candidate version no longer exists")
    canary.evaluation = comparison.model_dump(mode="json")
    # Ended before the pointer moves, so moving it does not end the canary again.
    _end(canary, status="promoted", reason="PROMOTED", actor=actor, now=now)
    db.flush()
    policies.activate_version(
        db, project=project, policy_name=policy.name, version=candidate.version, actor=actor
    )
    _audit(
        db,
        canary,
        actor=actor,
        event="canary.promoted",
        subject=policy.name,
        candidate_version=candidate.version,
        evidence=comparison.state,
    )
    return canary


# --- the watch --------------------------------------------------------------------------------


def _check(db: Session, canary_id: UUID, now: datetime) -> str | None:
    """Check one canary's guardrails. Returns why it ended, if it did."""
    canary = db.scalar(
        sa.select(PolicyCanary)
        .where(PolicyCanary.id == canary_id, PolicyCanary.status == "running")
        .with_for_update(skip_locked=True)
    )
    if canary is None:  # ended, or somebody is changing it right now
        return None
    policy = db.get(RoutingPolicy, canary.policy_id)
    if policy is None:
        return None
    comparison = compare(db, canary, now)
    canary.evaluation = comparison.model_dump(mode="json")
    canary.checked_at = now
    if policy.active_version_id != canary.baseline_version_id:
        policies.end_canary_of_moved_policy(db, policy=policy, actor=WATCH_ACTOR, now=now)
        return policies.CANARY_POLICY_MOVED
    if not comparison.breaches:
        return None
    reason = f"GUARDRAIL_{comparison.breaches[0]}"
    _end(canary, status="rolled_back", reason=reason, actor=WATCH_ACTOR, now=now)
    db.flush()
    _audit(
        db,
        canary,
        actor=WATCH_ACTOR,
        event="canary.rolled_back",
        subject=policy.name,
        breaches=list(comparison.breaches),
        baseline_finished=comparison.baseline.finished,
        candidate_finished=comparison.candidate.finished,
    )
    return reason


def check_running(engine: Engine, now: datetime) -> dict[UUID, str | None]:
    """Check every running canary, each in its own transaction. One failing check does
    not stop the others; its canary goes unchecked, and the gateway notices."""
    with Session(engine) as db:
        ids = list(db.scalars(sa.select(PolicyCanary.id).where(PolicyCanary.status == "running")))
    ended: dict[UUID, str | None] = {}
    for canary_id in ids:
        try:
            with Session(engine) as db, db.begin():
                ended[canary_id] = _check(db, canary_id, now)
        except Exception:
            logger.exception("checking canary %s failed", canary_id)
            continue
        if ended[canary_id] is not None:
            logger.warning("canary %s ended: %s", canary_id, ended[canary_id])
    return ended
