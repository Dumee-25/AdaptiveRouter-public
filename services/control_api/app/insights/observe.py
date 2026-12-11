"""Observe mode: what the shadow policy would have chosen, next to what was served.

Counts and agreement are computed in SQL over every shadow decision in the window.
The estimated difference compares the router's own estimates for both routes of the
same request, made at decision time from the same inputs. The shadow route was never
executed, so it is an estimate and never measured savings (SPEC.md 7.10).
"""

from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.connect import money
from app.identity.rbac import Permission
from app.insights.common import (
    Scope,
    Window,
    percent,
    policy_ref,
    policy_versions,
    project_names,
    project_ref,
)
from app.insights.schemas import (
    EstimatedDifference,
    EstimateSide,
    InsightsWindow,
    ObserveModeReport,
    RoutePair,
    ShadowVersionCount,
)
from app.models import Project, RoutingDecision, RoutingPolicy, ShadowDecision

S = ShadowDecision

# The estimated difference reads each pair's routing explanation (a JSON document),
# so it looks at the newest pairs only, and says so.
ESTIMATE_SAMPLE_LIMIT = 1000

METHODOLOGY = (
    "For the newest shadow decisions in the window (at most {limit}) that also have a "
    "recorded routing decision, the router's cost and latency estimates for the route "
    "it served are compared with its estimates for the route the shadow policy would "
    "have chosen. Both were computed at decision time from the same request features. "
    "Only pairs with an estimate on both sides are counted. The shadow route was never "
    "executed, so this is an estimated difference, not measured savings, and it says "
    "nothing about output quality."
)


def observe_mode(db: Session, scope: Scope, window: Window, project: Project) -> ObserveModeReport:
    where = [
        S.org_id == scope.org_id,
        S.project_id == project.id,
        S.created_at >= window.since,
        S.created_at < window.until,
    ]
    total = int(db.scalar(sa.select(sa.func.count(S.id)).where(*where)) or 0)

    version_rows = db.execute(
        sa.select(S.shadow_policy_version_id, sa.func.count())
        .where(*where)
        .group_by(S.shadow_policy_version_id)
    ).all()

    pairs: list[RoutePair] = []
    compared = agreed = 0
    for served, shadow, count in db.execute(
        sa.select(S.served_alias, S.would_select_alias, sa.func.count())
        .where(*where)
        .group_by(S.served_alias, S.would_select_alias)
    ):
        agrees = served is not None and served == shadow
        pairs.append(
            RoutePair(served_alias=served, shadow_alias=shadow, agrees=agrees, count=int(count))
        )
        if served is not None and shadow is not None:
            compared += int(count)
            agreed += int(count) if agrees else 0
    pairs.sort(key=lambda pair: (-pair.count, pair.served_alias or "", pair.shadow_alias or ""))

    active_version = None
    if project.default_policy_id is not None:
        active_version = db.scalar(
            sa.select(RoutingPolicy.active_version_id).where(
                RoutingPolicy.id == project.default_policy_id,
                RoutingPolicy.org_id == scope.org_id,
            )
        )
    names = policy_versions(
        db,
        scope.org_id,
        [active_version, project.shadow_policy_version_id, *(row[0] for row in version_rows)],
    )
    by_version = []
    for version_id, count in version_rows:
        ref = policy_ref(names, version_id)
        if ref is not None:
            by_version.append(ShadowVersionCount(policy=ref, count=int(count)))
    by_version.sort(key=lambda item: -item.count)

    estimates = None
    if total and scope.may(Permission.SPEND_READ):
        estimates = _estimated_difference(db, where)

    return ObserveModeReport(
        window=InsightsWindow(
            since=window.since, until=window.until, basis="shadow_decision_created_at"
        ),
        project=project_ref(project_names(db, scope.org_id, [project.id]), project.id),
        active_policy=policy_ref(names, active_version),
        shadow_policy=policy_ref(names, project.shadow_policy_version_id),
        shadow_decisions=total,
        by_shadow_version=by_version,
        compared=compared,
        agreed=agreed,
        agreement_percent=percent(agreed, compared),
        pairs=pairs,
        estimates=estimates,
    )


def _served_estimate(explanation: Any, alias: str | None) -> tuple[Decimal | None, int | None]:
    """The served route's cost and latency estimates from its routing explanation."""
    if alias is None or not isinstance(explanation, dict):
        return None, None
    for candidate in explanation.get("candidates") or []:
        if isinstance(candidate, dict) and candidate.get("deployment") == alias:
            cost = candidate.get("estimated_cost_usd")
            latency = candidate.get("predicted_latency_ms")
            return (
                None if cost is None else Decimal(str(cost)),
                latency if isinstance(latency, int) else None,
            )
    return None, None


def _nearest_rank(values: list[int], p: int) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[(p * len(ordered) + 99) // 100 - 1]


def _estimated_difference(db: Session, where: list[sa.ColumnElement[bool]]) -> EstimatedDifference:
    rows = db.execute(
        sa.select(
            S.estimated_cost_usd,
            S.predicted_latency_ms,
            RoutingDecision.selected_alias,
            RoutingDecision.candidate_snapshot,
        )
        .join(
            RoutingDecision,
            sa.and_(
                RoutingDecision.request_id == S.request_id,
                RoutingDecision.org_id == S.org_id,
            ),
        )
        .where(*where)
        .order_by(S.created_at.desc(), S.id.desc())
        .limit(ESTIMATE_SAMPLE_LIMIT + 1)
    ).all()
    sampled = len(rows) > ESTIMATE_SAMPLE_LIMIT
    rows = rows[:ESTIMATE_SAMPLE_LIMIT]

    served_cost = shadow_cost = Decimal(0)
    cost_pairs = 0
    served_latency: list[int] = []
    shadow_latency: list[int] = []
    for shadow_estimate, shadow_ms, served_alias, explanation in rows:
        cost, served_ms = _served_estimate(explanation, served_alias)
        if cost is not None and shadow_estimate is not None:
            served_cost += cost
            shadow_cost += Decimal(shadow_estimate)
            cost_pairs += 1
        if served_ms is not None and shadow_ms is not None:
            served_latency.append(served_ms)
            shadow_latency.append(int(shadow_ms))

    difference = None
    difference_percent = None
    if cost_pairs:
        delta = shadow_cost - served_cost
        difference = money(delta)
        if served_cost > 0:
            difference_percent = str((delta * 100 / served_cost).quantize(Decimal("0.1")))
    return EstimatedDifference(
        cost_pairs=cost_pairs,
        latency_pairs=len(served_latency),
        sample_limit=ESTIMATE_SAMPLE_LIMIT,
        sampled=sampled,
        served=EstimateSide(
            estimated_cost_usd=money(served_cost) if cost_pairs else None,
            predicted_latency_p50_ms=_nearest_rank(served_latency, 50),
            predicted_latency_p95_ms=_nearest_rank(served_latency, 95),
        ),
        shadow=EstimateSide(
            estimated_cost_usd=money(shadow_cost) if cost_pairs else None,
            predicted_latency_p50_ms=_nearest_rank(shadow_latency, 50),
            predicted_latency_p95_ms=_nearest_rank(shadow_latency, 95),
        ),
        cost_difference_usd=difference,
        cost_difference_percent=difference_percent,
        methodology=METHODOLOGY.format(limit=ESTIMATE_SAMPLE_LIMIT),
    )
