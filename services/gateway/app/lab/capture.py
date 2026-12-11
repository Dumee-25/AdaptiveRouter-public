"""A project's routing state as a stored-snapshot document (``adaptive_router.snapshots``).

The document carries what the engine reads and a few labels a report needs (model,
provider type, upstream host, rate card version). Never a credential, never a URL
beyond its host. Deployment names are the control plane's to add.
"""

from collections.abc import Collection
from dataclasses import replace
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

from adaptive_router.snapshots import (
    RoutingSnapshotDocument,
    SnapshotEvaluationSet,
    SnapshotEvidence,
    SnapshotQualityResult,
    SnapshotTokenStat,
    entry_for,
)

from app.routing.snapshot import LabState, TaskEvidence


def host_of(base_url: str) -> str | None:
    host = urlsplit(base_url).hostname
    return host.lower().rstrip(".") if host else None


def _evidence(evidence: TaskEvidence) -> SnapshotEvidence:
    stats = evidence.output_stats
    return SnapshotEvidence(
        evaluation_sets=[
            SnapshotEvaluationSet(
                name=info.name,
                version=info.version,
                task_class=info.task_class,
                scoring_method=info.scoring_method,
            )
            for info in sorted(evidence.evaluation_sets.values(), key=lambda item: item.name)
        ],
        quality_results=[
            SnapshotQualityResult(
                evaluation_set=record.evaluation_set,
                evaluation_set_version=record.evaluation_set_version,
                deployment_id=str(record.deployment_id),
                capability_version=record.capability_version,
                sample_count=record.sample_count,
                pass_rate=record.pass_rate,
                evaluated_at=record.evaluated_at,
            )
            for record in sorted(
                evidence.quality_results,
                key=lambda r: (
                    r.evaluation_set,
                    r.evaluation_set_version,
                    str(r.deployment_id),
                    r.capability_version,
                ),
            )
        ],
        output_by_deployment={
            str(deployment_id): SnapshotTokenStat(
                sample_count=stat.sample_count, average=stat.average
            )
            for deployment_id, stat in stats.by_deployment.items()
        },
        output_task_class=None
        if stats.task_class is None
        else SnapshotTokenStat(
            sample_count=stats.task_class.sample_count, average=stats.task_class.average
        ),
    )


def snapshot_document(
    state: LabState, *, open_aliases: Collection[str], captured_at: datetime
) -> RoutingSnapshotDocument:
    catalog = state.catalog
    entries = []
    for deployment in sorted(catalog.deployments, key=lambda d: d.alias):
        candidate = catalog.candidates.get(deployment.alias)
        if candidate is None:
            continue
        if deployment.alias in open_aliases:
            candidate = replace(candidate, circuit_open=True)
        rate_card_id = catalog.governance_of(deployment.alias).rate_card_id
        entries.append(
            entry_for(
                candidate,
                deployment_id=str(deployment.deployment_id) if deployment.deployment_id else None,
                model_id=deployment.model,
                provider_type=deployment.provider_type,
                host=host_of(deployment.base_url),
                rate_card_id=str(rate_card_id) if rate_card_id else None,
            )
        )
    return RoutingSnapshotDocument(
        captured_at=captured_at,
        deployments=entries,
        evidence={task: _evidence(found) for task, found in sorted(state.evidence.items())},
        budget_remaining_usd=state.budget_remaining_usd,
    )


def live_allowed(state: LabState, lab_hosts: Collection[str]) -> list[UUID]:
    """The deployments a live Lab call may reach: their host is on the operator's Lab list."""
    return sorted(
        (
            deployment.deployment_id
            for deployment in state.catalog.deployments
            if deployment.deployment_id is not None and host_of(deployment.base_url) in lab_hosts
        ),
        key=str,
    )
