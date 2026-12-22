"""What live shadow calls showed: the served and the shadow route of the same requests.

Unlike observe mode's estimates, both sides were measured (ADR 0048). Each pair is one
request, so the comparison is paired: differences are taken within a request, and the
interval says how far chance alone could have moved them.

Two things it does not say. The pairs are the requests on which the two policies *differ*,
so a difference here is not the difference over all traffic. And no request carries a right
answer, so matching answers measure agreement, never quality.
"""

from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from adaptive_router.statistics import (
    CONFIDENCE_LEVEL,
    PairedCounts,
    mcnemar_exact,
    median,
    median_interval,
    paired_difference,
    wilson_interval,
)
from sqlalchemy.orm import Session

from app.connect import money
from app.identity.rbac import Permission
from app.insights.common import (
    Scope,
    Window,
    as_money,
    policy_ref,
    policy_versions,
    project_names,
    project_ref,
)
from app.insights.schemas import (
    CodeCount,
    InsightsWindow,
    LiveShadowAnswers,
    LiveShadowCost,
    LiveShadowFailures,
    LiveShadowLatency,
    LiveShadowReport,
    LiveShadowRoute,
    RateInterval,
)
from app.models import LiveShadowResult, Project

L = LiveShadowResult

# The report reads whole pairs, so it looks at the newest ones only, and says so.
SAMPLE_LIMIT = 5000

CAVEATS = (
    "Only sampled requests on which the two policies chose different deployments are here, so "
    "these differences are not differences over all traffic.",
    "No request carries a right answer. Matching answers are agreement, not quality: both can "
    "be wrong, and two different answers can both be right.",
    "The shadow call is made just after the served one and is tried once, while a served "
    "request may have been retried or fallen back.",
)


def report(
    db: Session, scope: Scope, window: Window, project: Project, version_id: UUID | None
) -> LiveShadowReport:
    """One shadow version's pairs: the one asked for, else the project's current one."""
    chosen = version_id or project.shadow_policy_version_id
    where = [
        L.org_id == scope.org_id,
        L.project_id == project.id,
        L.policy_version_id == chosen,
        L.created_at >= window.since,
        L.created_at < window.until,
    ]
    rows: Sequence[Any] = []
    if chosen is not None:
        rows = db.execute(
            sa.select(
                L.outcome,
                L.reason,
                L.served_alias,
                L.served_succeeded,
                L.served_latency_ms,
                L.served_cost_usd,
                L.served_cost_uncertain,
                L.shadow_alias,
                L.shadow_latency_ms,
                L.shadow_cost_usd,
                L.shadow_cost_uncertain,
                L.answers_match,
            )
            .where(*where)
            .order_by(L.created_at.desc(), L.id)
            .limit(SAMPLE_LIMIT + 1)
        ).all()
    truncated = len(rows) > SAMPLE_LIMIT
    rows = rows[:SAMPLE_LIMIT]
    called = [row for row in rows if row.outcome != "skipped"]
    names = policy_versions(db, scope.org_id, [chosen])
    return LiveShadowReport(
        window=InsightsWindow(
            since=window.since, until=window.until, basis="live_shadow_created_at"
        ),
        project=project_ref(project_names(db, scope.org_id, [project.id]), project.id),
        shadow_policy=policy_ref(names, chosen),
        confidence=CONFIDENCE_LEVEL,
        sample_limit=SAMPLE_LIMIT,
        truncated=truncated,
        sampled=len(rows),
        called=len(called),
        skipped=_codes(row.reason for row in rows if row.outcome == "skipped"),
        failures=_failures(called),
        latency=_latency(called),
        cost=_cost(called) if scope.may(Permission.SPEND_READ) else None,
        answers=_answers(called),
        routes=_routes(called),
        caveats=list(CAVEATS),
    )


def _codes(codes: Any) -> list[CodeCount]:
    counted = Counter(code or "UNKNOWN" for code in codes)
    return [
        CodeCount(code=code, count=count)
        for code, count in sorted(counted.items(), key=lambda item: (-item[1], item[0]))
    ]


def _failures(called: Sequence[Any]) -> LiveShadowFailures:
    outcomes = Counter((bool(r.served_succeeded), r.outcome == "succeeded") for r in called)
    counts = PairedCounts(
        both=outcomes[True, True],
        only_first=outcomes[True, False],
        only_second=outcomes[False, True],
        neither=outcomes[False, False],
    )
    # Of successes, second minus first; a failure rate moves the other way.
    difference = paired_difference(counts)
    return LiveShadowFailures(
        pairs=len(called),
        served_failed=counts.only_second + counts.neither,
        shadow_failed=counts.only_first + counts.neither,
        only_served_failed=counts.only_second,
        only_shadow_failed=counts.only_first,
        rate_difference=None if difference is None else -difference.difference,
        rate_difference_interval=None
        if difference is None
        else RateInterval(lower=-difference.interval.upper, upper=-difference.interval.lower),
        p_value=mcnemar_exact(counts.only_first, counts.only_second) if called else None,
        shadow_codes=_codes(row.reason for row in called if row.outcome == "failed"),
    )


def _latency(called: Sequence[Any]) -> LiveShadowLatency:
    pairs = [
        (row.served_latency_ms, row.shadow_latency_ms)
        for row in called
        if row.served_latency_ms is not None and row.shadow_latency_ms is not None
    ]
    differences = [shadow - served for served, shadow in pairs]
    interval = median_interval(differences)
    return LiveShadowLatency(
        pairs=len(pairs),
        served_median_ms=median([served for served, _ in pairs]),
        shadow_median_ms=median([shadow for _, shadow in pairs]),
        median_difference_ms=median(differences),
        median_difference_interval=None
        if interval is None
        else RateInterval(lower=interval.lower, upper=interval.upper),
    )


def _cost(called: Sequence[Any]) -> LiveShadowCost:
    pairs = [
        row for row in called if row.served_cost_usd is not None and row.shadow_cost_usd is not None
    ]
    served = sum((as_money(row.served_cost_usd) for row in pairs), Decimal(0))
    shadow = sum((as_money(row.shadow_cost_usd) for row in pairs), Decimal(0))
    return LiveShadowCost(
        pairs=len(pairs),
        served_usd=money(served),
        shadow_usd=money(shadow),
        difference_usd=money(shadow - served),
        uncertain_pairs=sum(
            bool(row.served_cost_uncertain or row.shadow_cost_uncertain) for row in pairs
        ),
        spent_usd=money(
            sum((as_money(row.shadow_cost_usd) for row in called), Decimal(0)),
        ),
    )


def _answers(called: Sequence[Any]) -> LiveShadowAnswers:
    compared = [bool(row.answers_match) for row in called if row.answers_match is not None]
    matched = sum(compared)
    rate = matched / len(compared) if compared else None
    interval = None if rate is None else wilson_interval(rate, len(compared))
    return LiveShadowAnswers(
        compared=len(compared),
        matched=matched,
        agreement=rate,
        agreement_interval=None
        if interval is None
        else RateInterval(lower=interval.lower, upper=interval.upper),
    )


def _routes(called: Sequence[Any]) -> list[LiveShadowRoute]:
    pairs = Counter((row.served_alias, row.shadow_alias) for row in called)
    failed = Counter(
        (row.served_alias, row.shadow_alias) for row in called if row.outcome == "failed"
    )
    return [
        LiveShadowRoute(
            served_alias=served, shadow_alias=shadow, pairs=count, shadow_failed=failed[pair]
        )
        for pair, count in sorted(
            pairs.items(), key=lambda item: (-item[1], item[0][0] or "", item[0][1] or "")
        )
        for served, shadow in [pair]
    ]
