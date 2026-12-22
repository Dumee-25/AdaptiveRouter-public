"""Were the numbers routing decided by right? Predictions against what then happened.

Every decision stores what it believed of the deployment it chose: a latency estimate, a
cost estimate and a reliability prior. The attempt that followed says what was true. A
policy that ranks by these numbers can only be as good as they are, and an administrator's
declared prior is a guess until it is held against traffic (SPEC.md 7.4, ADR 0048).

Only the deployment that was chosen and called first is judged: a retry or a fallback was
not what the numbers were about, and nothing is known of the ones not called. Requests that
named a model alias are left out; no number chose for them.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from adaptive_router.statistics import CONFIDENCE_LEVEL, median, median_interval, wilson_interval
from sqlalchemy.orm import Session

from app.connect import money
from app.identity.rbac import Permission
from app.insights.common import (
    Scope,
    Window,
    as_money,
    deployment_names,
    deployment_ref,
    project_names,
    project_ref,
    request_filters,
)
from app.insights.schemas import (
    CalibrationReport,
    CostCalibration,
    DeploymentCalibration,
    InsightsWindow,
    LatencyCalibration,
    RateInterval,
    ReliabilityCalibration,
)
from app.models import InferenceRequest, Project, RoutingDecision, UpstreamAttempt

R = InferenceRequest
D = RoutingDecision
A = UpstreamAttempt

# Each row reads a stored explanation (a JSON document): the newest ones only.
SAMPLE_LIMIT = 2000
# What an attempt can say about reliability. A cancelled one says nothing: the caller left.
_JUDGED = ("succeeded", "failed", "interrupted")

CAVEATS = [
    "Only the deployment a decision chose is judged, on the requests it was chosen for. "
    "A deployment that is never chosen is never checked.",
    "Latency is compared for non-streaming calls that succeeded: a stream's duration also "
    "depends on how fast the caller reads.",
    "Cost is compared where the provider reported its usage. The estimate used an expected "
    "output length, so most of a difference is usually output length, not price.",
]


def report(db: Session, scope: Scope, window: Window, project: Project) -> CalibrationReport:
    rows = db.execute(
        sa.select(
            D.selected_alias,
            D.selected_deployment_id,
            D.candidate_snapshot,
            A.outcome,
            A.duration_ms,
            R.streamed,
            R.status,
            R.attempt_count,
            R.cost_usd,
            R.cost_uncertain,
        )
        .join(D, sa.and_(D.request_id == R.request_id, D.project_id == R.project_id))
        .join(
            A,
            sa.and_(
                A.request_id == R.id,
                A.project_id == R.project_id,
                A.ordinal == 1,
                A.alias == D.selected_alias,
            ),
        )
        .where(
            *request_filters(scope, window),
            R.origin == "api",
            D.reason != "EXPLICIT_ALIAS",
            A.outcome.in_(_JUDGED),
        )
        .order_by(R.started_at.desc(), R.id)
        .limit(SAMPLE_LIMIT + 1)
    ).all()
    truncated = len(rows) > SAMPLE_LIMIT
    rows = rows[:SAMPLE_LIMIT]
    groups: dict[tuple[str, UUID | None], list[tuple[Any, dict[str, Any]]]] = {}
    for row in rows:
        groups.setdefault((row.selected_alias, row.selected_deployment_id), []).append(
            (row, _believed(row.candidate_snapshot, row.selected_alias))
        )
    names = deployment_names(db, scope.org_id, [key[1] for key in groups])
    spend = scope.may(Permission.SPEND_READ)
    return CalibrationReport(
        window=InsightsWindow(since=window.since, until=window.until, basis="request_started_at"),
        project=project_ref(project_names(db, scope.org_id, [project.id]), project.id),
        confidence=CONFIDENCE_LEVEL,
        sample_limit=SAMPLE_LIMIT,
        truncated=truncated,
        requests=len(rows),
        deployments=[
            DeploymentCalibration(
                alias=alias,
                deployment=deployment_ref(names, deployment_id),
                requests=len(group),
                reliability=_reliability(group),
                latency=_latency(group),
                cost=_cost(group) if spend else None,
            )
            for (alias, deployment_id), group in sorted(
                groups.items(), key=lambda item: (-len(item[1]), item[0][0], str(item[0][1]))
            )
        ],
        caveats=CAVEATS,
    )


def _believed(explanation: Any, alias: str) -> dict[str, Any]:
    """The chosen candidate as the decision recorded it."""
    candidates = explanation.get("candidates") if isinstance(explanation, dict) else None
    for candidate in candidates or []:
        if isinstance(candidate, dict) and candidate.get("deployment") == alias:
            return candidate
    return {}


def _reliability(group: Sequence[tuple[Any, dict[str, Any]]]) -> ReliabilityCalibration:
    priors = [
        float(believed["reliability"])
        for _, believed in group
        if isinstance(believed.get("reliability"), int | float)
    ]
    succeeded = sum(row.outcome == "succeeded" for row, _ in group)
    observed = succeeded / len(group)
    interval = wilson_interval(observed, len(group))
    predicted = sum(priors) / len(priors) if priors else None
    return ReliabilityCalibration(
        predicted=None if predicted is None else round(predicted, 6),
        observed=round(observed, 6),
        succeeded=succeeded,
        samples=len(group),
        interval=RateInterval(lower=interval.lower, upper=interval.upper),
        consistent=None if predicted is None else interval.contains(predicted),
    )


def _latency(group: Sequence[tuple[Any, dict[str, Any]]]) -> LatencyCalibration:
    pairs = [
        (int(believed["predicted_latency_ms"]), int(row.duration_ms))
        for row, believed in group
        if row.outcome == "succeeded"
        and not row.streamed
        and row.duration_ms is not None
        and isinstance(believed.get("predicted_latency_ms"), int)
    ]
    differences = [observed - predicted for predicted, observed in pairs]
    interval = median_interval(differences)
    return LatencyCalibration(
        pairs=len(pairs),
        predicted_median_ms=median([predicted for predicted, _ in pairs]),
        observed_median_ms=median([observed for _, observed in pairs]),
        median_difference_ms=median(differences),
        median_difference_interval=None
        if interval is None
        else RateInterval(lower=interval.lower, upper=interval.upper),
        consistent=None if interval is None else interval.contains(0),
    )


def _cost(group: Sequence[tuple[Any, dict[str, Any]]]) -> CostCalibration:
    """One call, reported usage: then the request's cost is that deployment's cost."""
    pairs = [
        (Decimal(str(believed["estimated_cost_usd"])), as_money(row.cost_usd))
        for row, believed in group
        if row.status == "succeeded"
        and row.attempt_count == 1
        and row.cost_usd is not None
        and not row.cost_uncertain
        and believed.get("estimated_cost_usd") is not None
    ]
    estimated = sum((pair[0] for pair in pairs), Decimal(0))
    measured = sum((pair[1] for pair in pairs), Decimal(0))
    return CostCalibration(
        pairs=len(pairs),
        estimated_usd=money(estimated),
        calculated_usd=money(measured),
        ratio=str((measured / estimated).quantize(Decimal("0.01"))) if estimated > 0 else None,
    )
