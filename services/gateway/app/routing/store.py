"""Reading the routing state: the policy in force and the evidence it needs.

One ``snapshot`` call per request, and usually one statement (ADR 0045): the policy
pointers, the evidence and the budgets are read together, so they are also one consistent
view of the database. The *pointers* (which version is active, what the project's default
is, which canary runs, whether live shadow is approved) are read every time, so an
activation or a rollback takes effect on the next request.
The *documents* they point at are immutable (a database trigger enforces it), so a parsed
document is cached by version id and never re-read.

The project's *catalog* is kept for at most ``catalog_ttl_seconds`` (ADR 0043): a
change to an account, a deployment, an alias or a credential reaches every request
within that time, without a restart. It is the largest read a request makes, and
the one that changes least often.

Evidence (quality results, output statistics) and budgets are read per request too, never
cached.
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
from app.metering.ledger import period_start
from app.metering.tables import Money, budget_accounts, budget_periods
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


@dataclass(frozen=True, slots=True)
class _CanaryPointer:
    canary_id: UUID
    percent: int
    candidate: PolicyRef


@dataclass(frozen=True, slots=True)
class _State:
    """What the state statement found for a project and a task class."""

    served: PolicyRef | None
    shadow: PolicyRef | None
    # The served policy's canary, and the approval to call the shadow policy's choice:
    # only while they are in force.
    canary: _CanaryPointer | None
    live_shadow: LiveShadowApproval | None
    evidence: TaskEvidence
    budget_remaining_usd: Decimal | None
    budgeted: bool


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
            # Without a transaction: its ROLLBACK would make psycopg drop every statement
            # it has prepared on the connection, and requests would prepare them again.
            async with self._reads.connect() as connection:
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
            state = await self._state(connection, project_id, policy_name, task_class)
            served = await self._load(connection, project_id, state.served)
            shadow = await self._load(connection, project_id, state.shadow)
            canary = await self._load_canary(connection, project_id, state.canary)
        return RoutingSnapshot(
            catalog=catalog,
            served=served,
            shadow=shadow,
            evaluation_sets=state.evidence.evaluation_sets,
            quality_results=state.evidence.quality_results,
            output_stats=state.evidence.output_stats,
            budget_remaining_usd=state.budget_remaining_usd,
            budgeted=state.budgeted,
            canary=canary,
            live_shadow=state.live_shadow,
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
            states = {
                task_class: await self._state(connection, project_id, None, task_class)
                for task_class in sorted(set(task_classes))
            }
        # Every read found the project's budgets; the lowest, if one was charged meanwhile.
        remaining = [state.budget_remaining_usd for state in states.values()]
        return LabState(
            catalog,
            {task_class: state.evidence for task_class, state in states.items()},
            min((amount for amount in remaining if amount is not None), default=None),
            any(state.budgeted for state in states.values()),
        )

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

    # --- pointers, evidence and budgets ------------------------------------------

    async def _state(
        self, connection: AsyncConnection, project_id: UUID, name: str | None, task_class: str
    ) -> _State:
        """The policies in force (the one named, or the project's default, and the shadow),
        with the canary and the live shadow approval that apply to them, the task class's
        evidence, and what the project's budgets have left."""
        now = datetime.now(UTC)
        today = now.date()
        values: dict[str, Any] = {
            "project_id": project_id,
            "task_class": task_class,
            "day": period_start("daily", today),
            "month": period_start("monthly", today),
        }
        if name is not None:
            values["policy_name"] = name
        statement = _state_statement(named=name is not None)
        rows = (await connection.execute(statement, values)).all()
        return _read_state(rows, now)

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


def _canary_pointer(row: Any, served: PolicyRef | None, now: datetime) -> _CanaryPointer | None:
    """The served policy's canary, if its candidate may be served now.

    Only while its guardrails were checked recently: a canary that nobody is watching
    would keep sending requests to a candidate nobody would roll back (ADR 0047).
    """
    if row is None or served is None or row.at is None:
        return None
    if now - _utc(row.at) >= timedelta(seconds=GUARDRAIL_MAX_AGE_SECONDS):
        return None
    return _CanaryPointer(
        canary_id=row.id,
        percent=row.percent,
        candidate=PolicyRef(
            policy_id=served.policy_id,
            version_id=row.version_id,
            name=served.name,
            version=row.version,
            document_hash=row.detail,
        ),
    )


def _approval(row: Any, shadow: PolicyRef | None, now: datetime) -> LiveShadowApproval | None:
    """The approval to call the shadow policy's choice, until it expires (ADR 0048)."""
    if row is None or shadow is None or _utc(row.at) <= now:
        return None
    return LiveShadowApproval(
        config_id=row.id,
        sample_percent=row.percent,
        daily_limit_usd=Decimal(row.amount),
    )


def _read_state(rows: Sequence[Any], now: datetime) -> _State:
    pointers: dict[str, PolicyRef] = {}
    sets: dict[str, EvaluationSetInfo] = {}
    results: list[QualityRecord] = []
    by_deployment: dict[UUID, TokenStat] = {}
    aggregate: TokenStat | None = None
    remaining: list[Decimal] = []
    budgeted = False
    # The parts come back in no particular order, so these wait for their pointers.
    canary: Any = None
    approval: Any = None
    for row in rows:
        match row.kind:
            case "served" | "shadow":
                pointers[row.kind] = PolicyRef(
                    policy_id=row.id,
                    version_id=row.version_id,
                    name=row.name,
                    version=row.version,
                    document_hash=row.detail,
                )
            case "canary":
                canary = row
            case "live_shadow":
                approval = row
            case "evaluation_set":
                sets[row.name] = EvaluationSetInfo(row.name, row.version, row.task, row.detail)
            case "quality_result":
                results.append(
                    QualityRecord(
                        evaluation_set=row.name,
                        evaluation_set_version=row.version,
                        deployment_id=row.id,
                        capability_version=row.capability_version,
                        sample_count=row.sample_count,
                        pass_rate=Decimal(row.amount),
                        evaluated_at=_utc(row.at),
                    )
                )
            case "output_stat":
                stat = TokenStat(sample_count=row.sample_count, average=float(row.amount))
                if row.id == AGGREGATE_DEPLOYMENT_ID:
                    aggregate = stat
                else:
                    by_deployment[row.id] = stat
            case "budget":
                budgeted = True
                if row.detail == "hard":
                    remaining.append(max(Decimal(0), Decimal(row.amount) - Decimal(row.used)))
    served, shadow = pointers.get("served"), pointers.get("shadow")
    return _State(
        served=served,
        shadow=shadow,
        canary=_canary_pointer(canary, served, now),
        live_shadow=_approval(approval, shadow, now),
        evidence=TaskEvidence(
            sets, tuple(results), OutputStatsRecord(by_deployment, task_class=aggregate)
        ),
        # The tightest hard budget decides. This is what the router sees, not the atomic
        # check: the reservation is still what admits an attempt (``Ledger.reserve``).
        budget_remaining_usd=min(remaining, default=None),
        budgeted=budgeted,
    )


# The columns every part of the state statement has, in order. A part gives the ones that
# mean something for its rows; the rest are NULL.
_STATE_COLUMNS: dict[str, sa.types.TypeEngine[Any]] = {
    "id": sa.Uuid(),
    "version_id": sa.Uuid(),
    "name": sa.String(),
    "task": sa.String(),
    "detail": sa.String(),
    "version": sa.Integer(),
    "capability_version": sa.Integer(),
    "sample_count": sa.Integer(),
    "percent": sa.Integer(),
    "amount": Money,
    "used": Money,
    # When a result was measured, a canary's guardrails checked, or an approval ends.
    "at": sa.DateTime(timezone=True),
}


def _part(
    kind: str, source: sa.FromClause, *where: sa.ColumnElement[bool], **columns: Any
) -> sa.Select[Any]:
    # `kind` is one of the literals below, never input.
    shaped = [
        (columns[name] if name in columns else sa.cast(sa.null(), type_)).label(name)
        for name, type_ in _STATE_COLUMNS.items()
    ]
    return (
        sa.select(sa.literal_column(f"'{kind}'", sa.String).label("kind"), *shaped)
        .select_from(source)
        .where(*where)
    )


@functools.cache
def _state_statement(*, named: bool) -> sa.CompoundSelect[Any]:
    """Everything a decision needs besides the catalog, in one round trip, built once.

    One part for each kind of row, every one scoped by the project. They are independent
    reads of small, indexed tables; together they cost one trip through the event loop
    instead of five to seven, and see one snapshot of the database.
    """
    project_id = sa.bindparam("project_id", type_=sa.Uuid)
    task_class = sa.bindparam("task_class", type_=sa.String)
    policy, version = routing_policies, routing_policy_versions
    pointer = {
        "id": policy.c.id,
        "version_id": version.c.id,
        "name": policy.c.name,
        "version": version.c.version,
        "detail": version.c.document_hash,
    }
    active = policy.join(version, version.c.id == policy.c.active_version_id)
    if named:
        served = _part(
            "served",
            active,
            policy.c.project_id == project_id,
            policy.c.name == sa.bindparam("policy_name", type_=sa.String),
            version.c.project_id == project_id,
            **pointer,
        )
    else:
        served = _part(
            "served",
            projects.join(policy, policy.c.id == projects.c.default_policy_id).join(
                version, version.c.id == policy.c.active_version_id
            ),
            projects.c.id == project_id,
            policy.c.project_id == project_id,
            version.c.project_id == project_id,
            **pointer,
        )
    shadow = _part(
        "shadow",
        projects.join(version, version.c.id == projects.c.shadow_policy_version_id).join(
            policy, policy.c.id == version.c.policy_id
        ),
        projects.c.id == project_id,
        version.c.project_id == project_id,
        **pointer,
    )

    # The canary of the served policy. It joins on its baseline being the version in force,
    # so activating or rolling back a version ends its effect on the next request, whatever
    # its status. Read with the pointer, so the two can never disagree (ADR 0047).
    canaries, candidate = policy_canaries, routing_policy_versions.alias("candidate")
    canary = _part(
        "canary",
        (policy if named else projects.join(policy, policy.c.id == projects.c.default_policy_id))
        .join(
            canaries,
            sa.and_(
                canaries.c.policy_id == policy.c.id,
                canaries.c.baseline_version_id == policy.c.active_version_id,
            ),
        )
        .join(
            candidate,
            sa.and_(
                candidate.c.id == canaries.c.candidate_version_id,
                candidate.c.policy_id == canaries.c.policy_id,
                candidate.c.project_id == canaries.c.project_id,
            ),
        ),
        policy.c.name == sa.bindparam("policy_name", type_=sa.String)
        if named
        else projects.c.id == project_id,
        policy.c.project_id == project_id,
        canaries.c.project_id == project_id,
        canaries.c.status == "running",
        id=canaries.c.id,
        version_id=candidate.c.id,
        version=candidate.c.version,
        detail=candidate.c.document_hash,
        percent=canaries.c.percent,
        at=canaries.c.checked_at,
    )
    # The approval joins on the version it was given for: another shadow version is
    # observed but not called until somebody approves that one (ADR 0048).
    approvals = live_shadow_configs
    live_shadow = _part(
        "live_shadow",
        projects.join(
            approvals,
            sa.and_(
                approvals.c.project_id == projects.c.id,
                approvals.c.policy_version_id == projects.c.shadow_policy_version_id,
            ),
        ),
        projects.c.id == project_id,
        id=approvals.c.id,
        percent=approvals.c.sample_percent,
        amount=approvals.c.daily_limit_usd,
        at=approvals.c.expires_at,
    )

    # A gate's evaluation set must be for the task class it gates (checked when the policy
    # is published), so the sets of the request's task class are all the engine can use.
    sets, results = evaluation_sets, quality_gate_results
    evaluation_set = _part(
        "evaluation_set",
        sets,
        sets.c.project_id == project_id,
        sets.c.task_class == task_class,
        name=sets.c.name,
        task=sets.c.task_class,
        version=sets.c.version,
        detail=sets.c.scoring_method,
    )
    # The schema keeps one row per (set, set version, deployment, capability version), so
    # this is bounded by sets x deployments. If Lab ever keeps run history in this table,
    # read only the latest run per key here.
    quality_result = _part(
        "quality_result",
        results.join(sets, sets.c.id == results.c.evaluation_set_id),
        sets.c.project_id == project_id,
        sets.c.task_class == task_class,
        id=results.c.deployment_id,
        name=sets.c.name,
        version=results.c.evaluation_set_version,
        capability_version=results.c.capability_version,
        sample_count=results.c.sample_count,
        amount=results.c.pass_rate,
        at=results.c.evaluated_at,
    )
    stats = output_token_stats
    output_stat = _part(
        "output_stat",
        stats,
        stats.c.project_id == project_id,
        stats.c.task_class == task_class,
        id=stats.c.deployment_id,
        sample_count=stats.c.sample_count,
        amount=stats.c.rolling_average,
    )
    accounts, periods = budget_accounts, budget_periods
    budget = _part(
        "budget",
        accounts.outerjoin(
            periods,
            sa.and_(
                periods.c.budget_id == accounts.c.id,
                periods.c.period_start
                == sa.case(
                    (accounts.c.period == "monthly", sa.bindparam("month", type_=sa.Date)),
                    else_=sa.bindparam("day", type_=sa.Date),
                ),
            ),
        ),
        accounts.c.project_id == project_id,
        id=accounts.c.id,
        detail=accounts.c.limit_mode,
        amount=accounts.c.limit_usd,
        # No counter yet: nothing was reserved in this period.
        used=sa.func.coalesce(periods.c.spent_usd + periods.c.reserved_usd, 0),
    )
    return sa.union_all(
        served,
        shadow,
        canary,
        live_shadow,
        evaluation_set,
        quality_result,
        output_stat,
        budget,
    )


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
