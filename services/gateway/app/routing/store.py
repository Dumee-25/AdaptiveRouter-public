"""Reading the routing state: the policy in force and the evidence it needs.

One ``snapshot`` call per request, on one connection. The *pointers* (which
version is active, what the project's default is) are read every time, so an
activation or a rollback takes effect on the next request. The *documents* they
point at are immutable (a database trigger enforces it), so a parsed document
is cached by version id and never re-read.

Evidence (quality results, output statistics) is read per request too. It is a
small, indexed read; a bounded-staleness cache is an optimisation to make once
measured, not before.
"""

from collections import OrderedDict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from adaptive_router import (
    EvaluationSetInfo,
    OutputTokenStats,
    PolicyDocument,
    QualityResult,
    TokenStat,
    parse_policy,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.tables import projects
from app.routing.snapshot import LoadedPolicy, PolicyRef, RoutingSnapshot
from app.routing.tables import (
    evaluation_sets,
    output_token_stats,
    quality_gate_results,
    routing_policies,
    routing_policy_versions,
)

DOCUMENT_CACHE_SIZE = 128


class PolicyDocumentError(Exception):
    """A stored policy version could not be read as a policy.

    It was validated when it was published, so this means the stored data or the
    schema has changed underneath it. The request is refused, never guessed at.
    """


class RoutingStore(Protocol):
    async def snapshot(
        self, project_id: UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        """The policy in force (named, or the project's default) and its evidence."""
        ...

    async def ping(self) -> bool:
        """Whether the store is reachable and has the tables routing needs."""
        ...


def _utc(value: datetime) -> datetime:
    # SQLite returns naive timestamps; everything is stored in UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _ref(row: Any) -> PolicyRef | None:
    if row is None:
        return None
    return PolicyRef(
        policy_id=row.policy_id,
        version_id=row.version_id,
        name=row.name,
        version=row.version,
        document_hash=row.document_hash,
    )


class SqlRoutingStore:
    def __init__(self, engine: AsyncEngine, *, cache_size: int = DOCUMENT_CACHE_SIZE) -> None:
        self._engine = engine
        self._cache_size = cache_size
        self._documents: OrderedDict[tuple[UUID, str], PolicyDocument] = OrderedDict()

    async def ping(self) -> bool:
        try:
            async with self._engine.connect() as connection:
                for table in (
                    routing_policies,
                    routing_policy_versions,
                    evaluation_sets,
                    quality_gate_results,
                    output_token_stats,
                ):
                    await connection.execute(sa.select(table).limit(1))
        except sa.exc.SQLAlchemyError:
            return False
        return True

    async def snapshot(
        self, project_id: UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        async with self._engine.connect() as connection:
            served_ref = await self._served_pointer(connection, project_id, policy_name)
            shadow_ref = await self._shadow_pointer(connection, project_id)
            served = await self._load(connection, project_id, served_ref)
            shadow = await self._load(connection, project_id, shadow_ref)
            sets, results = await self._evidence(connection, project_id, task_class)
            stats = await self._output_stats(connection, project_id, task_class)
        return RoutingSnapshot(
            served=served,
            shadow=shadow,
            evaluation_sets=sets,
            quality_results=results,
            output_stats=stats,
        )

    # --- pointers ----------------------------------------------------------------

    async def _served_pointer(
        self, connection: AsyncConnection, project_id: UUID, name: str | None
    ) -> PolicyRef | None:
        policy, version = routing_policies, routing_policy_versions
        columns = (
            policy.c.id.label("policy_id"),
            policy.c.name,
            version.c.id.label("version_id"),
            version.c.version,
            version.c.document_hash,
        )
        if name is not None:
            statement = (
                sa.select(*columns)
                .select_from(policy.join(version, version.c.id == policy.c.active_version_id))
                .where(
                    policy.c.project_id == project_id,
                    policy.c.name == name,
                    version.c.project_id == project_id,
                )
            )
        else:
            statement = (
                sa.select(*columns)
                .select_from(
                    projects.join(policy, policy.c.id == projects.c.default_policy_id).join(
                        version, version.c.id == policy.c.active_version_id
                    )
                )
                .where(
                    projects.c.id == project_id,
                    policy.c.project_id == project_id,
                    version.c.project_id == project_id,
                )
            )
        return _ref((await connection.execute(statement)).first())

    async def _shadow_pointer(
        self, connection: AsyncConnection, project_id: UUID
    ) -> PolicyRef | None:
        policy, version = routing_policies, routing_policy_versions
        statement = (
            sa.select(
                policy.c.id.label("policy_id"),
                policy.c.name,
                version.c.id.label("version_id"),
                version.c.version,
                version.c.document_hash,
            )
            .select_from(
                projects.join(version, version.c.id == projects.c.shadow_policy_version_id).join(
                    policy, policy.c.id == version.c.policy_id
                )
            )
            .where(projects.c.id == project_id, version.c.project_id == project_id)
        )
        return _ref((await connection.execute(statement)).first())

    # --- immutable documents -----------------------------------------------------

    async def _load(
        self, connection: AsyncConnection, project_id: UUID, ref: PolicyRef | None
    ) -> LoadedPolicy | None:
        if ref is None:
            return None
        key = (ref.version_id, ref.document_hash)
        cached = self._documents.get(key)
        if cached is not None:
            self._documents.move_to_end(key)
            return LoadedPolicy(ref, cached)

        statement = sa.select(routing_policy_versions.c.document).where(
            routing_policy_versions.c.id == ref.version_id,
            routing_policy_versions.c.project_id == project_id,
        )
        row = (await connection.execute(statement)).first()
        if row is None:
            raise PolicyDocumentError("a policy version disappeared while it was being read")
        document, report = parse_policy(row.document)
        if document is None:
            codes = ", ".join(issue.code for issue in report.errors)
            raise PolicyDocumentError(
                f"policy version {ref.version_id} is not a valid document ({codes})"
            )
        self._documents[key] = document
        while len(self._documents) > self._cache_size:
            self._documents.popitem(last=False)
        return LoadedPolicy(ref, document)

    # --- evidence ----------------------------------------------------------------

    async def _evidence(
        self, connection: AsyncConnection, project_id: UUID, task_class: str
    ) -> tuple[dict[str, EvaluationSetInfo], tuple[QualityResult, ...]]:
        # A gate's evaluation set must be for the task class it gates (checked when
        # the policy is published), so the sets of the request's task class are
        # all the engine can use.
        set_rows = (
            await connection.execute(
                sa.select(evaluation_sets).where(
                    evaluation_sets.c.project_id == project_id,
                    evaluation_sets.c.task_class == task_class,
                )
            )
        ).all()
        if not set_rows:
            return {}, ()
        sets = {
            row.name: EvaluationSetInfo(row.name, row.version, row.task_class, row.scoring_method)
            for row in set_rows
        }
        names = {row.id: row.name for row in set_rows}

        # The schema keeps one row per (set, set version, deployment, capability
        # version), so this is bounded by sets x deployments. If Lab ever keeps run
        # history in this table, read only the latest run per key here.
        r = quality_gate_results
        result_rows = (
            await connection.execute(sa.select(r).where(r.c.evaluation_set_id.in_(list(names))))
        ).all()
        results = tuple(
            QualityResult(
                evaluation_set=names[row.evaluation_set_id],
                evaluation_set_version=row.evaluation_set_version,
                deployment_alias=row.deployment_alias,
                capability_version=row.capability_version,
                sample_count=row.sample_count,
                pass_rate=Decimal(row.pass_rate),
                evaluated_at=_utc(row.evaluated_at),
            )
            for row in result_rows
        )
        return sets, results

    async def _output_stats(
        self, connection: AsyncConnection, project_id: UUID, task_class: str
    ) -> OutputTokenStats:
        rows = (
            await connection.execute(
                sa.select(
                    output_token_stats.c.deployment_alias,
                    output_token_stats.c.sample_count,
                    output_token_stats.c.rolling_average,
                ).where(
                    output_token_stats.c.project_id == project_id,
                    output_token_stats.c.task_class == task_class,
                )
            )
        ).all()
        by_deployment: dict[str, TokenStat] = {}
        aggregate: TokenStat | None = None
        for row in rows:
            stat = TokenStat(sample_count=row.sample_count, average=float(row.rolling_average))
            if row.deployment_alias == "":
                aggregate = stat
            else:
                by_deployment[row.deployment_alias] = stat
        return OutputTokenStats(by_deployment=by_deployment, task_class=aggregate)
