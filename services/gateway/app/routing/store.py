"""Reading the routing state: the policy in force and the evidence it needs.

One ``snapshot`` call per request, on one connection. The *pointers* (which
version is active, what the project's default is) are read every time, so an
activation or a rollback takes effect on the next request. The *documents* they
point at are immutable (a database trigger enforces it), so a parsed document
is cached by version id and never re-read.

The project's *catalog* is kept for at most ``catalog_ttl_seconds`` (ADR 0043): a
change to an account, a deployment, an alias or a credential reaches every request
within that time, without a restart. It is the largest read a request makes, and
the one that changes least often.

Evidence (quality results, output statistics) is read per request too. It is a
small, indexed read; a bounded-staleness cache is an optimisation to make once
measured, not before.
"""

import functools
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from adaptive_router import (
    GUARDRAIL_MAX_AGE_SECONDS,
    EvaluationSetInfo,
    PolicyDocument,
    TokenStat,
    parse_policy,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.tables import projects
from app.catalog import Catalog
from app.metering.ledger import budget_view
from app.metering.tables import budget_accounts, budget_periods
from app.routing.catalog_store import CatalogRow, CatalogRules, build_catalog
from app.routing.snapshot import (
    LabState,
    LiveShadowApproval,
    LoadedCanary,
    LoadedPolicy,
    OutputStatsRecord,
    PolicyRef,
    QualityRecord,
    RoutingSnapshot,
    TaskEvidence,
)
from app.routing.tables import (
    AGGREGATE_DEPLOYMENT_ID,
    alias_deployments,
    capability_profiles,
    deployments,
    evaluation_sets,
    live_shadow_configs,
    model_aliases,
    output_token_stats,
    policy_canaries,
    provider_accounts,
    quality_gate_results,
    rate_cards,
    routing_policies,
    routing_policy_versions,
)

logger = logging.getLogger("tenax.gateway.routing")

DOCUMENT_CACHE_SIZE = 128
# Projects whose catalog is kept at once; past it the least recently used goes.
CATALOG_CACHE_SIZE = 1024


class PolicyDocumentError(Exception):
    """A stored policy version could not be read as a policy.

    It was validated when it was published, so this means the stored data or the
    schema has changed underneath it. The request is refused, never guessed at.
    """


class RoutingStore(Protocol):
    async def snapshot(
        self, project_id: UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        """The project's catalog, the policy in force (named, or its default) and the evidence."""
        ...

    async def catalog(self, project_id: UUID) -> Catalog:
        """Just the project's catalog (for ``GET /v1/models``)."""
        ...

    async def lab_state(
        self, org_id: UUID, project_id: UUID, task_classes: Sequence[str]
    ) -> LabState | None:
        """The catalog and the evidence for these task classes, with no policy (Tenax Lab).

        None when the project does not exist or belongs to another organization.
        """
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


@dataclass(frozen=True, slots=True)
class _CanaryPointer:
    canary_id: UUID
    percent: int
    candidate: PolicyRef


def _canary_pointer(row: Any, now: datetime) -> _CanaryPointer | None:
    """The canary joined to the served pointer, if its candidate may be served now.

    Only while its guardrails were checked recently: a canary that nobody is watching
    would keep sending requests to a candidate nobody would roll back (ADR 0046).
    """
    if row is None or row.canary_id is None or row.canary_checked_at is None:
        return None
    if now - _utc(row.canary_checked_at) >= timedelta(seconds=GUARDRAIL_MAX_AGE_SECONDS):
        return None
    return _CanaryPointer(
        canary_id=row.canary_id,
        percent=row.canary_percent,
        candidate=PolicyRef(
            policy_id=row.policy_id,
            version_id=row.candidate_version_id,
            name=row.name,
            version=row.candidate_version,
            document_hash=row.candidate_hash,
        ),
    )


class SqlRoutingStore:
    def __init__(
        self,
        engine: AsyncEngine,
        rules: CatalogRules,
        *,
        cache_size: int = DOCUMENT_CACHE_SIZE,
        catalog_ttl_seconds: float = 0.0,
        catalog_cache_size: int = CATALOG_CACHE_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._engine = engine
        # Reads run without a transaction: under READ COMMITTED each statement takes
        # its own snapshot either way, and this saves a BEGIN and a ROLLBACK round trip
        # per read. It shares the engine's pool.
        self._reads = engine.execution_options(isolation_level="AUTOCOMMIT")
        self._rules = rules
        self._cache_size = cache_size
        self._documents: OrderedDict[tuple[UUID, str], PolicyDocument] = OrderedDict()
        # project id -> (read at, catalog). 0 seconds keeps nothing. A catalog is
        # immutable (frozen dataclasses, read-only mappings), so requests share it.
        self._catalog_ttl = catalog_ttl_seconds
        self._catalog_cache_size = catalog_cache_size
        self._clock = clock
        self._catalogs: OrderedDict[UUID, tuple[float, Catalog]] = OrderedDict()

    async def ping(self) -> bool:
        try:
            async with self._engine.connect() as connection:
                for table in (
                    routing_policies,
                    routing_policy_versions,
                    policy_canaries,
                    live_shadow_configs,
                    evaluation_sets,
                    quality_gate_results,
                    output_token_stats,
                    provider_accounts,
                    deployments,
                    capability_profiles,
                    rate_cards,
                    model_aliases,
                    alias_deployments,
                    budget_accounts,
                    budget_periods,
                ):
                    await connection.execute(sa.select(table).limit(1))
        except sa.exc.SQLAlchemyError:
            return False
        return True

    async def snapshot(
        self, project_id: UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        async with self._reads.connect() as connection:
            catalog = await self._catalog(connection, project_id)
            served_ref, canary_ref = await self._served_pointer(connection, project_id, policy_name)
            shadow_ref, live_shadow = await self._shadow_pointer(connection, project_id)
            served = await self._load(connection, project_id, served_ref)
            shadow = await self._load(connection, project_id, shadow_ref)
            canary = await self._load_canary(connection, project_id, canary_ref)
            sets, results = await self._evidence(connection, project_id, task_class)
            stats = await self._output_stats(connection, project_id, task_class)
            budgets = await budget_view(
                connection, org_id=None, project_id=project_id, today=datetime.now(UTC).date()
            )
        return RoutingSnapshot(
            catalog=catalog,
            served=served,
            shadow=shadow,
            evaluation_sets=sets,
            quality_results=results,
            output_stats=stats,
            budget_remaining_usd=budgets.remaining_usd,
            canary=canary,
            live_shadow=live_shadow,
        )

    async def catalog(self, project_id: UUID) -> Catalog:
        async with self._reads.connect() as connection:
            return await self._catalog(connection, project_id)

    async def lab_state(
        self, org_id: UUID, project_id: UUID, task_classes: Sequence[str]
    ) -> LabState | None:
        async with self._reads.connect() as connection:
            owner = (
                await connection.execute(
                    sa.select(projects.c.org_id).where(projects.c.id == project_id)
                )
            ).scalar_one_or_none()
            if owner is None or owner != org_id:
                return None
            catalog = await self._catalog(connection, project_id)
            evidence: dict[str, TaskEvidence] = {}
            for task_class in sorted(set(task_classes)):
                sets, results = await self._evidence(connection, project_id, task_class)
                stats = await self._output_stats(connection, project_id, task_class)
                evidence[task_class] = TaskEvidence(sets, results, stats)
            budgets = await budget_view(
                connection, org_id=org_id, project_id=project_id, today=datetime.now(UTC).date()
            )
        return LabState(catalog, evidence, budgets.remaining_usd)

    # --- the catalog -------------------------------------------------------------

    async def _catalog(self, connection: AsyncConnection, project_id: UUID) -> Catalog:
        """The project's catalog, read at most ``catalog_ttl_seconds`` ago.

        Kept by project id only: the read is scoped by the project, so one project's
        entry can never answer for another. A failed read keeps nothing, and an entry
        past its time is never served, even when the database is unreachable.
        """
        if self._catalog_ttl <= 0:
            return await self._read_catalog(connection, project_id)
        now = self._clock()
        cached = self._catalogs.get(project_id)
        if cached is not None and now - cached[0] < self._catalog_ttl:
            return cached[1]
        catalog = await self._read_catalog(connection, project_id)
        # Stamped with the time the read started, so an entry never outlives the TTL
        # counted from what the database said.
        self._catalogs[project_id] = (now, catalog)
        self._catalogs.move_to_end(project_id)
        while len(self._catalogs) > self._catalog_cache_size:
            self._catalogs.popitem(last=False)
        return catalog

    async def _read_catalog(self, connection: AsyncConnection, project_id: UUID) -> Catalog:
        """The project's aliases, each with the deployment behind it.

        Everything is scoped by the project, and a deployment is only joined
        through the organization that owns both it and the alias, so another
        tenant's row cannot be reached even by a bad foreign key.
        """
        rows = (
            await connection.execute(
                _catalog_statement(),
                {"project_id": project_id, "today": datetime.now(UTC).date()},
            )
        ).all()
        return build_catalog([_catalog_row(row) for row in rows], self._rules)

    # --- pointers ----------------------------------------------------------------

    async def _served_pointer(
        self, connection: AsyncConnection, project_id: UUID, name: str | None
    ) -> tuple[PolicyRef | None, _CanaryPointer | None]:
        """The active version and, in the same statement, the policy's running canary.

        The canary joins on its baseline being the version in force, so activating or
        rolling back a version ends its effect on the next request, whatever its status.
        """
        policy, version = routing_policies, routing_policy_versions
        canary = policy_canaries
        candidate = routing_policy_versions.alias("candidate")
        columns = (
            policy.c.id.label("policy_id"),
            policy.c.name,
            version.c.id.label("version_id"),
            version.c.version,
            version.c.document_hash,
            canary.c.id.label("canary_id"),
            canary.c.percent.label("canary_percent"),
            canary.c.checked_at.label("canary_checked_at"),
            candidate.c.id.label("candidate_version_id"),
            candidate.c.version.label("candidate_version"),
            candidate.c.document_hash.label("candidate_hash"),
        )
        # Inner between the two, outer to the policy: no canary, or one without its
        # candidate, leaves the served pointer as it is.
        running = canary.join(
            candidate,
            sa.and_(
                candidate.c.id == canary.c.candidate_version_id,
                candidate.c.policy_id == canary.c.policy_id,
                candidate.c.project_id == canary.c.project_id,
            ),
        )
        in_force = sa.and_(
            canary.c.policy_id == policy.c.id,
            canary.c.project_id == project_id,
            canary.c.status == "running",
            canary.c.baseline_version_id == version.c.id,
        )
        if name is not None:
            statement = (
                sa.select(*columns)
                .select_from(
                    policy.join(version, version.c.id == policy.c.active_version_id).outerjoin(
                        running, in_force
                    )
                )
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
                    projects.join(policy, policy.c.id == projects.c.default_policy_id)
                    .join(version, version.c.id == policy.c.active_version_id)
                    .outerjoin(running, in_force)
                )
                .where(
                    projects.c.id == project_id,
                    policy.c.project_id == project_id,
                    version.c.project_id == project_id,
                )
            )
        row = (await connection.execute(statement)).first()
        return _ref(row), _canary_pointer(row, datetime.now(UTC))

    async def _shadow_pointer(
        self, connection: AsyncConnection, project_id: UUID
    ) -> tuple[PolicyRef | None, LiveShadowApproval | None]:
        """The shadow version and, in the same statement, the approval to call its choice.

        The approval joins on the version it was given for: another shadow version is
        observed but not called until somebody approves that one.
        """
        policy, version = routing_policies, routing_policy_versions
        approval = live_shadow_configs
        statement = (
            sa.select(
                policy.c.id.label("policy_id"),
                policy.c.name,
                version.c.id.label("version_id"),
                version.c.version,
                version.c.document_hash,
                approval.c.id.label("approval_id"),
                approval.c.sample_percent,
                approval.c.daily_limit_usd,
                approval.c.expires_at,
            )
            .select_from(
                projects.join(version, version.c.id == projects.c.shadow_policy_version_id)
                .join(policy, policy.c.id == version.c.policy_id)
                .outerjoin(
                    approval,
                    sa.and_(
                        approval.c.project_id == projects.c.id,
                        approval.c.policy_version_id == version.c.id,
                    ),
                )
            )
            .where(projects.c.id == project_id, version.c.project_id == project_id)
        )
        row = (await connection.execute(statement)).first()
        if row is None or row.approval_id is None or _utc(row.expires_at) <= datetime.now(UTC):
            return _ref(row), None
        return _ref(row), LiveShadowApproval(
            config_id=row.approval_id,
            sample_percent=row.sample_percent,
            daily_limit_usd=Decimal(row.daily_limit_usd),
        )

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

    async def _load_canary(
        self, connection: AsyncConnection, project_id: UUID, pointer: _CanaryPointer | None
    ) -> LoadedCanary | None:
        if pointer is None:
            return None
        try:
            candidate = await self._load(connection, project_id, pointer.candidate)
        except PolicyDocumentError as exc:
            # The policy in force is fine, so requests are served under it.
            logger.error("canary %s is ignored: %s", pointer.canary_id, exc)
            return None
        if candidate is None:
            return None
        return LoadedCanary(pointer.canary_id, pointer.percent, candidate)

    # --- evidence ----------------------------------------------------------------

    async def _evidence(
        self, connection: AsyncConnection, project_id: UUID, task_class: str
    ) -> tuple[dict[str, EvaluationSetInfo], tuple[QualityRecord, ...]]:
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
            QualityRecord(
                evaluation_set=names[row.evaluation_set_id],
                evaluation_set_version=row.evaluation_set_version,
                deployment_id=row.deployment_id,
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
    ) -> OutputStatsRecord:
        rows = (
            await connection.execute(
                sa.select(
                    output_token_stats.c.deployment_id,
                    output_token_stats.c.sample_count,
                    output_token_stats.c.rolling_average,
                ).where(
                    output_token_stats.c.project_id == project_id,
                    output_token_stats.c.task_class == task_class,
                )
            )
        ).all()
        by_deployment: dict[UUID, TokenStat] = {}
        aggregate: TokenStat | None = None
        for row in rows:
            stat = TokenStat(sample_count=row.sample_count, average=float(row.rolling_average))
            if row.deployment_id == AGGREGATE_DEPLOYMENT_ID:
                aggregate = stat
            else:
                by_deployment[row.deployment_id] = stat
        return OutputStatsRecord(by_deployment=by_deployment, task_class=aggregate)


@functools.cache
def _catalog_statement() -> sa.Select[Any]:
    """The catalog query, built once: constructing it costs more than running it.

    Its parameters are bound per call (`project_id`, `today`), so the statement and
    its compiled form are shared by every request.
    """
    latest_rate = (
        sa.select(rate_cards.c.id)
        .where(
            rate_cards.c.deployment_id == deployments.c.id,
            rate_cards.c.valid_from <= sa.bindparam("today", type_=sa.Date),
        )
        .order_by(rate_cards.c.valid_from.desc(), rate_cards.c.created_at.desc())
        .limit(1)
        .correlate(deployments)
        .scalar_subquery()
    )
    return (
        sa.select(
            model_aliases.c.alias,
            alias_deployments.c.priority,
            deployments.c.id.label("deployment_id"),
            deployments.c.org_id,
            deployments.c.name.label("deployment_name"),
            deployments.c.model_id,
            deployments.c.region,
            deployments.c.region_verified,
            deployments.c.enabled,
            deployments.c.capability_version,
            deployments.c.connect_timeout_seconds,
            deployments.c.first_byte_timeout_seconds,
            deployments.c.stream_idle_timeout_seconds,
            deployments.c.request_deadline_seconds,
            deployments.c.latency_prior,
            deployments.c.reliability_prior,
            deployments.c.max_concurrency,
            deployments.c.rate_limit_rpm,
            provider_accounts.c.id.label("provider_account_id"),
            provider_accounts.c.provider_type,
            provider_accounts.c.vendor,
            provider_accounts.c.base_url,
            provider_accounts.c.status.label("provider_status"),
            provider_accounts.c.secret_sealed,
            capability_profiles.c.capabilities,
            capability_profiles.c.context_window,
            capability_profiles.c.max_output_tokens,
            rate_cards.c.id.label("rate_card_id"),
            rate_cards.c.currency,
            rate_cards.c.input_per_million,
            rate_cards.c.output_per_million,
            rate_cards.c.source.label("rate_source"),
            rate_cards.c.verified.label("rate_verified"),
            rate_cards.c.valid_from,
        )
        .select_from(
            model_aliases.join(
                alias_deployments,
                sa.and_(
                    alias_deployments.c.alias_id == model_aliases.c.id,
                    alias_deployments.c.org_id == model_aliases.c.org_id,
                    alias_deployments.c.project_id == model_aliases.c.project_id,
                ),
            )
            .join(
                deployments,
                sa.and_(
                    deployments.c.id == alias_deployments.c.deployment_id,
                    deployments.c.org_id == model_aliases.c.org_id,
                ),
            )
            .join(
                provider_accounts,
                sa.and_(
                    provider_accounts.c.id == deployments.c.provider_account_id,
                    provider_accounts.c.org_id == deployments.c.org_id,
                ),
            )
            .join(
                capability_profiles,
                sa.and_(
                    capability_profiles.c.deployment_id == deployments.c.id,
                    capability_profiles.c.version == deployments.c.capability_version,
                ),
            )
            .outerjoin(rate_cards, rate_cards.c.id == latest_rate)
        )
        .where(
            model_aliases.c.project_id == sa.bindparam("project_id", type_=sa.Uuid),
            model_aliases.c.status == "active",
            alias_deployments.c.approval_status == "approved",
        )
    )


def _catalog_row(row: Any) -> CatalogRow:
    return CatalogRow(
        alias=row.alias,
        priority=row.priority,
        deployment_id=row.deployment_id,
        org_id=row.org_id,
        deployment_name=row.deployment_name,
        model_id=row.model_id,
        region=row.region,
        region_verified=bool(row.region_verified),
        enabled=bool(row.enabled),
        capability_version=row.capability_version,
        connect_timeout_seconds=row.connect_timeout_seconds,
        first_byte_timeout_seconds=row.first_byte_timeout_seconds,
        stream_idle_timeout_seconds=row.stream_idle_timeout_seconds,
        request_deadline_seconds=row.request_deadline_seconds,
        latency_prior=row.latency_prior if isinstance(row.latency_prior, dict) else None,
        reliability_prior=row.reliability_prior,
        provider_account_id=row.provider_account_id,
        provider_type=row.provider_type,
        vendor=row.vendor,
        base_url=row.base_url,
        provider_status=row.provider_status,
        sealed_credential=bytes(row.secret_sealed) if row.secret_sealed is not None else None,
        capabilities=row.capabilities if isinstance(row.capabilities, dict) else {},
        context_window=row.context_window,
        max_output_tokens=row.max_output_tokens,
        rate_currency=row.currency,
        rate_input_per_million=None
        if row.input_per_million is None
        else Decimal(row.input_per_million),
        rate_output_per_million=None
        if row.output_per_million is None
        else Decimal(row.output_per_million),
        rate_source=row.rate_source,
        rate_verified=bool(row.rate_verified),
        rate_valid_from=row.valid_from,
        rate_card_id=row.rate_card_id,
        max_concurrency=row.max_concurrency,
        rate_limit_rpm=row.rate_limit_rpm,
    )
