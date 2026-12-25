"""SqlRoutingStore against a real (SQLite) database: policies, evidence and the catalog."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from adaptive_router import PolicyDocument
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth.tables import metadata, projects
from app.metering.tables import budget_accounts, budget_periods
from app.routing.catalog_store import CatalogRules
from app.routing.store import PolicyDocumentError, SqlRoutingStore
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
from tests.conftest import policy_document

pytestmark = pytest.mark.anyio

PROJECT = uuid.UUID(int=0x10)
OTHER_PROJECT = uuid.UUID(int=0x20)
ORG = uuid.UUID(int=0x1)
OTHER_ORG = uuid.UUID(int=0x2)

FAST_ID = uuid.UUID(int=0xFA57)
CHEAP_ID = uuid.UUID(int=0xC4EA)

RULES = CatalogRules(
    allowed_hosts=frozenset({"upstream.test", "second.test"}),
    require_https=False,
    connect_timeout_seconds=1.0,
    first_byte_timeout_seconds=2.0,
    stream_idle_timeout_seconds=2.0,
    request_deadline_seconds=5.0,
)


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'routing.sqlite').as_posix()}")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    yield created
    await created.dispose()


@pytest.fixture
def store(engine: AsyncEngine) -> SqlRoutingStore:
    return SqlRoutingStore(engine, RULES)


def dump(document: PolicyDocument) -> dict[str, Any]:
    return document.model_dump(mode="json")


class Seeder:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def project(self, project_id: uuid.UUID = PROJECT) -> None:
        async with self.engine.begin() as c:
            await c.execute(
                sa.insert(projects).values(
                    id=project_id,
                    org_id=ORG,
                    environment="development",
                    task_classes=["general", "classify"],
                )
            )

    async def policy(
        self,
        name: str,
        *,
        project_id: uuid.UUID = PROJECT,
        versions: int = 1,
        active: int | None = 1,
        default: bool = False,
        document: dict[str, Any] | None = None,
    ) -> list[uuid.UUID]:
        """A policy with ``versions`` versions, version ``active`` active. Returns version ids."""
        policy_id = uuid.uuid4()
        version_ids = [uuid.uuid4() for _ in range(versions)]
        async with self.engine.begin() as c:
            await c.execute(
                sa.insert(routing_policies).values(
                    id=policy_id,
                    project_id=project_id,
                    name=name,
                    active_version_id=None if active is None else version_ids[active - 1],
                )
            )
            for number, version_id in enumerate(version_ids, start=1):
                body = document or dump(policy_document(["a", "b"]))
                await c.execute(
                    sa.insert(routing_policy_versions).values(
                        id=version_id,
                        policy_id=policy_id,
                        project_id=project_id,
                        version=number,
                        document={**body, "name": name},
                        document_hash=f"hash-{name}-{number}",
                    )
                )
            if default:
                await c.execute(
                    sa.update(projects)
                    .where(projects.c.id == project_id)
                    .values(default_policy_id=policy_id)
                )
        return version_ids

    async def activate(self, name: str, version_id: uuid.UUID) -> None:
        async with self.engine.begin() as c:
            await c.execute(
                sa.update(routing_policies)
                .where(routing_policies.c.name == name)
                .values(active_version_id=version_id)
            )

    async def shadow(self, version_id: uuid.UUID, project_id: uuid.UUID = PROJECT) -> None:
        async with self.engine.begin() as c:
            await c.execute(
                sa.update(projects)
                .where(projects.c.id == project_id)
                .values(shadow_policy_version_id=version_id)
            )


@pytest.fixture
async def seed(engine: AsyncEngine) -> Seeder:
    seeder = Seeder(engine)
    await seeder.project()
    return seeder


def count_document_reads(engine: AsyncEngine) -> list[str]:
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        if statement.startswith("SELECT routing_policy_versions.document"):
            statements.append(statement)

    return statements


# --- which policy is in force -----------------------------------------------------------


async def test_the_projects_default_policy_is_the_one_in_force(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    await seed.policy("balanced", default=True)
    await seed.policy("other")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.served is not None
    assert (snapshot.served.ref.name, snapshot.served.ref.version) == ("balanced", 1)
    assert snapshot.served.document.routing.strategy == "priority"
    assert snapshot.shadow is None


async def test_a_named_policy_is_found_by_name(seed: Seeder, store: SqlRoutingStore) -> None:
    await seed.policy("balanced", default=True)
    await seed.policy("escalation")

    snapshot = await store.snapshot(PROJECT, policy_name="escalation", task_class="general")

    assert snapshot.served is not None
    assert snapshot.served.ref.name == "escalation"


async def test_a_policy_with_no_active_version_is_not_in_force(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    await seed.policy("draft", versions=2, active=None, default=True)

    by_default = await store.snapshot(PROJECT, policy_name=None, task_class="general")
    by_name = await store.snapshot(PROJECT, policy_name="draft", task_class="general")

    assert by_default.served is None
    assert by_name.served is None


async def test_nothing_is_in_force_for_a_project_with_no_policies(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.served is None
    assert snapshot.shadow is None


async def test_another_projects_policies_are_invisible(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    await seed.project(OTHER_PROJECT)
    foreign = await seed.policy("theirs", project_id=OTHER_PROJECT, default=True)
    await seed.shadow(foreign[0], project_id=PROJECT)  # a pointer that crosses projects

    by_name = await store.snapshot(PROJECT, policy_name="theirs", task_class="general")
    by_default = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert by_name.served is None
    assert by_default.served is None
    assert by_default.shadow is None  # a cross-project shadow pointer is not followed


async def test_an_activation_is_seen_by_the_next_request(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    versions = await seed.policy("balanced", versions=2, active=1, default=True)

    first = await store.snapshot(PROJECT, policy_name=None, task_class="general")
    await seed.activate("balanced", versions[1])
    second = await store.snapshot(PROJECT, policy_name=None, task_class="general")
    await seed.activate("balanced", versions[0])  # a rollback
    third = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert [s.served.ref.version for s in (first, second, third) if s.served] == [1, 2, 1]


async def test_the_shadow_version_is_loaded_alongside(seed: Seeder, store: SqlRoutingStore) -> None:
    await seed.policy("balanced", default=True)
    cheapest = await seed.policy("cheapest", versions=2, active=1)
    await seed.shadow(cheapest[1])  # a version that is not the active one

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.shadow is not None
    assert (snapshot.shadow.ref.name, snapshot.shadow.ref.version) == ("cheapest", 2)
    assert snapshot.served is not None
    assert snapshot.served.ref.name == "balanced"


# --- immutable documents are cached -------------------------------------------------------


async def test_a_version_is_read_once_however_often_it_is_used(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    reads = count_document_reads(engine)
    versions = await seed.policy("balanced", versions=2, active=1, default=True)

    for _ in range(3):
        await store.snapshot(PROJECT, policy_name=None, task_class="general")
    assert len(reads) == 1

    await seed.activate("balanced", versions[1])  # a new version is read once, then cached too
    for _ in range(3):
        await store.snapshot(PROJECT, policy_name=None, task_class="general")
    assert len(reads) == 2


async def test_the_same_version_serving_and_shadowing_is_read_once(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    reads = count_document_reads(engine)
    versions = await seed.policy("balanced", default=True)
    await seed.shadow(versions[0])

    await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert len(reads) == 1


async def test_the_cache_is_bounded(seed: Seeder, engine: AsyncEngine) -> None:
    small = SqlRoutingStore(engine, RULES, cache_size=2)
    reads = count_document_reads(engine)
    for name in ("a", "b", "c"):
        await seed.policy(name)
        await small.snapshot(PROJECT, policy_name=name, task_class="general")
    assert len(reads) == 3

    await small.snapshot(PROJECT, policy_name="a", task_class="general")  # evicted, read again

    assert len(reads) == 4


async def test_a_stored_document_that_is_not_a_policy_is_refused(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    await seed.policy("broken", default=True, document={"schema_version": 1, "nope": True})

    with pytest.raises(PolicyDocumentError, match="not a valid document"):
        await store.snapshot(PROJECT, policy_name=None, task_class="general")


# --- evidence ----------------------------------------------------------------------------------


async def add_set(
    engine: AsyncEngine,
    name: str,
    task_class: str,
    *,
    version: int = 1,
    project_id: uuid.UUID = PROJECT,
) -> uuid.UUID:
    set_id = uuid.uuid4()
    async with engine.begin() as c:
        await c.execute(
            sa.insert(evaluation_sets).values(
                id=set_id,
                project_id=project_id,
                name=name,
                task_class=task_class,
                version=version,
                scoring_method="exact_match",
            )
        )
    return set_id


async def add_result(
    engine: AsyncEngine,
    set_id: uuid.UUID,
    deployment_id: uuid.UUID,
    *,
    rate: str,
    set_version: int = 1,
) -> None:
    async with engine.begin() as c:
        await c.execute(
            sa.insert(quality_gate_results).values(
                id=uuid.uuid4(),
                evaluation_set_id=set_id,
                evaluation_set_version=set_version,
                deployment_id=deployment_id,
                capability_version=1,
                sample_count=200,
                pass_rate=Decimal(rate),
                evaluated_at=datetime(2026, 10, 1, tzinfo=UTC),
            )
        )


async def test_evidence_is_the_sets_and_results_of_the_requests_task_class(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    tickets = await add_set(engine, "tickets", "classify", version=3)
    notes = await add_set(engine, "notes", "summarize")
    await add_result(engine, tickets, FAST_ID, rate="0.97", set_version=3)
    await add_result(engine, tickets, CHEAP_ID, rate="0.80", set_version=2)  # stale
    await add_result(engine, notes, FAST_ID, rate="0.50")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="classify")

    assert set(snapshot.evaluation_sets) == {"tickets"}
    assert snapshot.evaluation_sets["tickets"].version == 3
    results = {(r.deployment_id, r.evaluation_set_version): r for r in snapshot.quality_results}
    assert set(results) == {(FAST_ID, 3), (CHEAP_ID, 2)}
    assert results[(FAST_ID, 3)].pass_rate == Decimal("0.97")
    assert results[(FAST_ID, 3)].evaluated_at.tzinfo is not None
    assert results[(FAST_ID, 3)].sample_count == 200
    assert results[(FAST_ID, 3)].evaluation_set == "tickets"


async def test_other_projects_evidence_is_not_read(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    await seed.project(OTHER_PROJECT)
    theirs = await add_set(engine, "tickets", "classify", project_id=OTHER_PROJECT)
    await add_result(engine, theirs, FAST_ID, rate="1.0")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="classify")

    assert snapshot.evaluation_sets == {}
    assert snapshot.quality_results == ()


async def test_output_statistics_split_into_deployments_and_the_task_class(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    async with engine.begin() as c:
        for deployment_id, count, average in (
            (AGGREGATE_DEPLOYMENT_ID, 120, "310.5"),
            (FAST_ID, 40, "420"),
            (CHEAP_ID, 3, "90"),
        ):
            await c.execute(
                sa.insert(output_token_stats).values(
                    project_id=PROJECT,
                    task_class="classify",
                    deployment_id=deployment_id,
                    org_id=ORG,
                    sample_count=count,
                    rolling_average=Decimal(average),
                    updated_at=datetime(2026, 10, 1, tzinfo=UTC),
                )
            )
        await c.execute(  # another task class: not part of this request's picture
            sa.insert(output_token_stats).values(
                project_id=PROJECT,
                task_class="summarize",
                deployment_id=FAST_ID,
                org_id=ORG,
                sample_count=9,
                rolling_average=Decimal("999"),
                updated_at=datetime(2026, 10, 1, tzinfo=UTC),
            )
        )

    stats = (await store.snapshot(PROJECT, policy_name=None, task_class="classify")).output_stats

    assert stats.task_class is not None
    assert (stats.task_class.sample_count, stats.task_class.average) == (120, 310.5)
    assert {d: (s.sample_count, s.average) for d, s in stats.by_deployment.items()} == {
        FAST_ID: (40, 420.0),
        CHEAP_ID: (3, 90.0),
    }


async def test_no_evidence_is_an_empty_snapshot_not_an_error(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.evaluation_sets == {}
    assert snapshot.quality_results == ()
    assert snapshot.output_stats.by_deployment == {}
    assert snapshot.output_stats.task_class is None
    assert snapshot.catalog.deployments == ()
    assert (snapshot.budgeted, snapshot.budget_remaining_usd) == (False, None)


async def add_budget(
    engine: AsyncEngine,
    limit: str,
    *,
    period: str = "daily",
    mode: str = "hard",
    project_id: uuid.UUID = PROJECT,
    used: tuple[date, str, str] | None = None,
) -> None:
    """A budget and, with ``used``, one period's counter (its start, spent, reserved)."""
    budget_id = uuid.uuid4()
    async with engine.begin() as c:
        await c.execute(
            sa.insert(budget_accounts).values(
                id=budget_id,
                org_id=ORG,
                project_id=project_id,
                period=period,
                limit_usd=Decimal(limit),
                currency="USD",
                limit_mode=mode,
            )
        )
        if used is not None:
            start, spent, reserved = used
            await c.execute(
                sa.insert(budget_periods).values(
                    budget_id=budget_id,
                    period_start=start,
                    org_id=ORG,
                    project_id=project_id,
                    spent_usd=Decimal(spent),
                    uncertain_usd=Decimal(0),
                    reserved_usd=Decimal(reserved),
                    updated_at=datetime.now(UTC),
                )
            )


async def test_the_tightest_hard_budget_is_what_is_left(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    today = datetime.now(UTC).date()
    await add_budget(engine, "5", period="monthly", used=(today.replace(day=1), "1.5", "0.25"))
    await add_budget(engine, "4", period="daily", used=(today, "0.5", "0.25"))
    await add_budget(engine, "0.01", mode="soft")  # reserved against, never a limit
    await add_budget(engine, "0.02", project_id=OTHER_PROJECT)

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.budgeted
    assert snapshot.budget_remaining_usd == Decimal("3.25")  # both spent and held count


async def test_a_budget_not_used_this_period_has_all_of_its_limit(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    await add_budget(engine, "2", used=(yesterday, "1.9", "0"))

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.budget_remaining_usd == Decimal(2)


async def test_an_overspent_budget_has_nothing_left_rather_than_less(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    today = datetime.now(UTC).date()
    await add_budget(engine, "1", used=(today, "1.2", "0"))

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.budget_remaining_usd == 0


async def test_a_soft_budget_alone_is_a_budget_without_a_limit(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    await add_budget(engine, "1", mode="soft")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert (snapshot.budgeted, snapshot.budget_remaining_usd) == (True, None)


@pytest.mark.parametrize("name", [None, "main"])
async def test_a_snapshot_is_one_statement_once_the_policy_and_catalog_are_known(
    seed: Seeder, engine: AsyncEngine, name: str | None
) -> None:
    """Every statement is a trip through the event loop for all the requests it overlaps."""
    store = SqlRoutingStore(engine, RULES, catalog_ttl_seconds=2.0)
    one, two = await seed.policy("main", versions=2, default=True)
    (shadow,) = await seed.policy("next")
    await seed.shadow(shadow)
    canary_id = await add_canary(engine, one, two)
    config_id = await approve(engine, shadow)
    tickets = await add_set(engine, "tickets", "classify")
    await add_result(engine, tickets, FAST_ID, rate="0.97")
    await add_budget(engine, "1")
    await store.snapshot(PROJECT, policy_name=name, task_class="classify")
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    snapshot = await store.snapshot(PROJECT, policy_name=name, task_class="classify")

    assert len(statements) == 1
    assert snapshot.served is not None
    assert snapshot.served.ref.name == "main"
    assert snapshot.shadow is not None
    assert snapshot.shadow.ref.name == "next"
    assert snapshot.canary is not None
    assert snapshot.canary.canary_id == canary_id
    assert snapshot.canary.candidate.ref.version_id == two
    assert snapshot.live_shadow is not None
    assert snapshot.live_shadow.config_id == config_id
    assert len(snapshot.quality_results) == 1
    assert snapshot.budget_remaining_usd == 1


# --- the catalog ---------------------------------------------------------------------------------

TODAY = datetime.now(UTC).date()


class Catalogs:
    """Rows of the control plane's catalog tables, as the Connect API would have written them."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def account(
        self,
        name: str,
        *,
        org_id: uuid.UUID = ORG,
        base_url: str = "http://upstream.test/v1",
        status: str = "active",
        vendor: str = "mock",
        sealed: bytes | None = b"sealed-bytes",
    ) -> uuid.UUID:
        account_id = uuid.uuid4()
        async with self.engine.begin() as c:
            await c.execute(
                sa.insert(provider_accounts).values(
                    id=account_id,
                    org_id=org_id,
                    name=name,
                    provider_type="openai_compatible",
                    vendor=vendor,
                    base_url=base_url,
                    secret_sealed=sealed,
                    status=status,
                )
            )
        return account_id

    async def deployment(
        self,
        name: str,
        account_id: uuid.UUID,
        *,
        org_id: uuid.UUID = ORG,
        deployment_id: uuid.UUID | None = None,
        model_id: str = "upstream-model",
        region: str | None = None,
        region_verified: bool = False,
        enabled: bool = True,
        capability_version: int = 1,
        capabilities: dict[str, Any] | None = None,
        context_window: int | None = 8192,
        max_output_tokens: int | None = 1024,
        **columns: Any,
    ) -> uuid.UUID:
        """``columns`` carries the timeouts, ``latency_prior`` or ``reliability_prior``."""
        new_id = deployment_id or uuid.uuid4()
        async with self.engine.begin() as c:
            await c.execute(
                sa.insert(deployments).values(
                    id=new_id,
                    org_id=org_id,
                    provider_account_id=account_id,
                    name=name,
                    model_id=model_id,
                    region=region,
                    region_verified=region_verified,
                    enabled=enabled,
                    capability_version=capability_version,
                    **columns,
                )
            )
            await c.execute(
                sa.insert(capability_profiles).values(
                    deployment_id=new_id,
                    version=capability_version,
                    capabilities=capabilities
                    if capabilities is not None
                    else {
                        "chat": True,
                        "streaming": True,
                        "stream_usage": True,
                        "system_messages": True,
                        "developer_role": False,
                    },
                    context_window=context_window,
                    max_output_tokens=max_output_tokens,
                )
            )
        return new_id

    async def rate(
        self,
        deployment_id: uuid.UUID,
        *,
        input_per_million: str,
        output_per_million: str,
        valid_from: date,
        created_at: datetime | None = None,
        verified: bool = False,
    ) -> None:
        async with self.engine.begin() as c:
            await c.execute(
                sa.insert(rate_cards).values(
                    id=uuid.uuid4(),
                    deployment_id=deployment_id,
                    currency="USD",
                    input_per_million=Decimal(input_per_million),
                    output_per_million=Decimal(output_per_million),
                    source="admin_declared",
                    verified=verified,
                    valid_from=valid_from,
                    created_at=created_at or datetime(2026, 1, 1, tzinfo=UTC),
                )
            )

    async def alias(
        self,
        alias: str,
        *deployment_ids: uuid.UUID,
        project_id: uuid.UUID = PROJECT,
        org_id: uuid.UUID = ORG,
        status: str = "active",
        approval: str = "approved",
    ) -> uuid.UUID:
        """An alias in a project, pointing at the deployments in priority order."""
        alias_id = uuid.uuid4()
        async with self.engine.begin() as c:
            await c.execute(
                sa.insert(model_aliases).values(
                    id=alias_id, org_id=org_id, project_id=project_id, alias=alias, status=status
                )
            )
            for priority, deployment_id in enumerate(deployment_ids):
                await c.execute(
                    sa.insert(alias_deployments).values(
                        alias_id=alias_id,
                        deployment_id=deployment_id,
                        org_id=org_id,
                        project_id=project_id,
                        priority=priority,
                        approval_status=approval,
                    )
                )
        return alias_id


@pytest.fixture
def catalogs(engine: AsyncEngine) -> Catalogs:
    return Catalogs(engine)


async def test_a_project_without_aliases_has_an_empty_catalog(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    catalog = await store.catalog(PROJECT)

    assert catalog.deployments == ()
    assert dict(catalog.candidates) == {}


async def test_an_alias_resolves_to_its_deployment_and_account(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary", sealed=b"opaque-credential-bytes")
    deployment = await catalogs.deployment(
        "fast-small",
        account,
        deployment_id=FAST_ID,
        model_id="provider-model-1",
        region="eu-west-1",
        region_verified=True,
        connect_timeout_seconds=0.5,
        first_byte_timeout_seconds=1.5,
        stream_idle_timeout_seconds=3.0,
        request_deadline_seconds=9.0,
        latency_prior={"ttfb_ms": 250, "ms_per_output_token": "12.5", "verified": True},
        reliability_prior=0.995,
    )
    await catalogs.alias("fast", deployment)

    catalog = await store.catalog(PROJECT)

    called = catalog.get("fast")
    assert called is not None
    assert called.deployment_id == deployment
    assert called.org_id == ORG
    assert called.provider_account_id == account
    assert called.model == "provider-model-1"
    assert called.base_url == "http://upstream.test/v1"
    assert called.sealed_credential == b"opaque-credential-bytes"
    assert called.capabilities.streaming is True
    assert called.capabilities.developer_role is False
    assert (called.connect_timeout_seconds, called.first_byte_timeout_seconds) == (0.5, 1.5)
    assert (called.stream_idle_timeout_seconds, called.request_deadline_seconds) == (3.0, 9.0)

    candidate = catalog.candidates["fast"]
    assert candidate.enabled is True
    assert candidate.provider == "mock"
    assert (candidate.region, candidate.region_verified) == ("eu-west-1", True)
    assert candidate.capability_version == 1
    assert candidate.capabilities.context_window == 8192
    assert candidate.capabilities.max_output_tokens == 1024
    assert candidate.reliability == 0.995
    assert candidate.latency is not None
    assert (candidate.latency.ttfb_ms, candidate.latency.ms_per_output_token) == (
        250,
        Decimal("12.5"),
    )
    assert candidate.rate_card is None  # no price recorded: never invented


async def test_unset_timeouts_inherit_the_operators_defaults(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    await catalogs.alias("fast", await catalogs.deployment("fast-small", account))

    called = (await store.catalog(PROJECT)).get("fast")

    assert called is not None
    assert (called.connect_timeout_seconds, called.first_byte_timeout_seconds) == (1.0, 2.0)
    assert (called.stream_idle_timeout_seconds, called.request_deadline_seconds) == (2.0, 5.0)


async def test_the_rate_card_in_force_today_is_the_latest_valid_one(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    deployment = await catalogs.deployment("fast-small", account)
    await catalogs.rate(
        deployment,
        input_per_million="1.0",
        output_per_million="2.0",
        valid_from=TODAY - timedelta(days=90),
    )
    await catalogs.rate(
        deployment,
        input_per_million="0.5",
        output_per_million="1.5",
        valid_from=TODAY - timedelta(days=3),
        verified=True,
    )
    await catalogs.rate(  # takes effect in the future: not yet a price anyone pays
        deployment,
        input_per_million="9.0",
        output_per_million="9.0",
        valid_from=TODAY + timedelta(days=30),
    )
    await catalogs.alias("fast", deployment)

    candidate = (await store.catalog(PROJECT)).candidates["fast"]

    assert candidate.rate_card is not None
    assert candidate.rate_card.input_per_million == Decimal("0.5")
    assert candidate.rate_card.output_per_million == Decimal("1.5")
    assert candidate.rate_card.verified is True
    assert candidate.rate_card.effective_from == TODAY - timedelta(days=3)


async def test_only_the_rate_card_of_the_aliased_deployment_is_used(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    fast = await catalogs.deployment("fast-small", account)
    cheap = await catalogs.deployment("cheap-large", account)
    await catalogs.rate(fast, input_per_million="3", output_per_million="6", valid_from=TODAY)
    await catalogs.rate(cheap, input_per_million="0.1", output_per_million="0.2", valid_from=TODAY)
    await catalogs.alias("cheap", cheap)

    catalog = await store.catalog(PROJECT)

    assert set(catalog.candidates) == {"cheap"}
    rate = catalog.candidates["cheap"].rate_card
    assert rate is not None
    assert rate.input_per_million == Decimal("0.1")


async def test_an_alias_uses_the_first_usable_deployment_by_priority(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    broken_account = await catalogs.account("suspended", status="disabled")
    primary = await catalogs.deployment("primary-model", broken_account)
    backup = await catalogs.deployment("backup-model", account)
    spare = await catalogs.deployment("spare-model", account)
    await catalogs.alias("fast", primary, backup, spare)

    called = (await store.catalog(PROJECT)).get("fast")

    assert called is not None
    assert called.deployment_id == backup  # the primary's provider account is disabled


async def test_an_alias_with_nothing_usable_stays_visible_but_disabled(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    off = await catalogs.deployment("fast-small", account, enabled=False)
    await catalogs.alias("fast", off)

    catalog = await store.catalog(PROJECT)

    assert catalog.get("fast") is not None  # so the refusal can name it
    assert catalog.candidates["fast"].enabled is False


async def test_a_provider_that_is_not_active_is_not_routable(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    for status in ("pending", "failed", "disabled"):
        account = await catalogs.account(f"acct-{status}", status=status)
        deployment = await catalogs.deployment(f"model-{status}", account)
        await catalogs.alias(f"alias-{status}", deployment)

    catalog = await store.catalog(PROJECT)

    assert {a: c.enabled for a, c in catalog.candidates.items()} == {
        "alias-pending": False,
        "alias-failed": False,
        "alias-disabled": False,
    }


async def test_an_endpoint_the_operator_no_longer_allows_is_not_routable(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    allowed = await catalogs.account("ok", base_url="http://second.test/v1")
    removed = await catalogs.account("removed", base_url="http://gone.test/v1")
    metadata_host = await catalogs.account("metadata", base_url="http://169.254.169.254/latest")
    await catalogs.alias("ok", await catalogs.deployment("m1", allowed))
    await catalogs.alias("removed", await catalogs.deployment("m2", removed))
    await catalogs.alias("metadata", await catalogs.deployment("m3", metadata_host))

    catalog = await store.catalog(PROJECT)

    assert {a: c.enabled for a, c in catalog.candidates.items()} == {
        "ok": True,
        "removed": False,
        "metadata": False,
    }


async def test_https_is_required_when_the_operator_says_so(
    seed: Seeder, engine: AsyncEngine, catalogs: Catalogs
) -> None:
    strict = SqlRoutingStore(
        engine,
        CatalogRules(
            allowed_hosts=RULES.allowed_hosts,
            require_https=True,
            connect_timeout_seconds=1.0,
            first_byte_timeout_seconds=2.0,
            stream_idle_timeout_seconds=2.0,
            request_deadline_seconds=5.0,
        ),
    )
    insecure = await catalogs.account("plain", base_url="http://upstream.test/v1")
    secure = await catalogs.account("tls", base_url="https://upstream.test/v1")
    await catalogs.alias("plain", await catalogs.deployment("m1", insecure))
    await catalogs.alias("tls", await catalogs.deployment("m2", secure))

    catalog = await strict.catalog(PROJECT)

    assert catalog.candidates["plain"].enabled is False
    assert catalog.candidates["tls"].enabled is True


async def test_timeouts_that_cannot_work_make_the_deployment_unroutable(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    impossible = await catalogs.deployment(
        "bad-timeouts",
        account,
        connect_timeout_seconds=5.0,
        first_byte_timeout_seconds=2.0,
        request_deadline_seconds=3.0,
    )
    await catalogs.alias("fast", impossible)

    catalog = await store.catalog(PROJECT)

    assert catalog.candidates["fast"].enabled is False
    called = catalog.get("fast")
    assert called is not None
    # whatever else, an adapter is never handed a budget that cannot be met
    assert called.connect_timeout_seconds < called.first_byte_timeout_seconds
    assert called.first_byte_timeout_seconds <= called.request_deadline_seconds


async def test_aliases_that_are_not_active_or_not_approved_are_not_offered(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    await catalogs.alias("live", await catalogs.deployment("m1", account))
    await catalogs.alias("retired", await catalogs.deployment("m2", account), status="retired")
    await catalogs.alias("pending", await catalogs.deployment("m3", account), approval="pending")

    catalog = await store.catalog(PROJECT)

    assert set(catalog.candidates) == {"live"}
    assert [d.alias for d in catalog.deployments] == ["live"]


async def test_the_capability_profile_of_the_current_version_is_used(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs, engine: AsyncEngine
) -> None:
    account = await catalogs.account("primary")
    deployment = await catalogs.deployment(
        "fast-small",
        account,
        capability_version=2,
        capabilities={"chat": True, "streaming": False},
        max_output_tokens=256,
    )
    async with engine.begin() as c:  # an earlier version of the profile, no longer current
        await c.execute(
            sa.insert(capability_profiles).values(
                deployment_id=deployment,
                version=1,
                capabilities={"chat": True, "streaming": True, "stream_usage": True},
                context_window=1000,
                max_output_tokens=4096,
            )
        )
    await catalogs.alias("fast", deployment)

    catalog = await store.catalog(PROJECT)

    called = catalog.get("fast")
    assert called is not None
    assert called.capabilities.streaming is False
    candidate = catalog.candidates["fast"]
    assert candidate.capability_version == 2
    assert candidate.capabilities.streaming is False
    assert candidate.capabilities.max_output_tokens == 256


async def test_each_project_sees_only_its_own_aliases(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    await seed.project(OTHER_PROJECT)
    account = await catalogs.account("primary")
    deployment = await catalogs.deployment("shared-model", account)
    await catalogs.alias("mine", deployment, project_id=PROJECT)
    await catalogs.alias("also-mine", deployment, project_id=PROJECT)
    await catalogs.alias("sibling", deployment, project_id=OTHER_PROJECT)

    mine = await store.catalog(PROJECT)
    sibling = await store.catalog(OTHER_PROJECT)

    assert {d.alias for d in mine.deployments} == {"mine", "also-mine"}
    assert {d.alias for d in sibling.deployments} == {"sibling"}


async def test_another_organizations_deployment_is_never_reached(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    """Even if a link row pointed across organizations, the join refuses to follow it."""
    theirs_account = await catalogs.account("theirs", org_id=OTHER_ORG)
    theirs = await catalogs.deployment("their-model", theirs_account, org_id=OTHER_ORG)
    mine_account = await catalogs.account("mine")
    mine = await catalogs.deployment("my-model", mine_account)
    await catalogs.alias("mine", mine)
    # A bad row: this project's alias linked to a deployment owned by another organization.
    await catalogs.alias("smuggled", theirs, org_id=ORG)

    catalog = await store.catalog(PROJECT)

    assert {d.alias for d in catalog.deployments} == {"mine"}
    assert all(d.org_id == ORG for d in catalog.deployments)


async def test_the_snapshot_carries_the_catalog(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    account = await catalogs.account("primary")
    await catalogs.alias("fast", await catalogs.deployment("fast-small", account))
    await seed.policy("balanced", default=True)

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.catalog.get("fast") is not None
    assert snapshot.served is not None


async def test_a_change_to_the_catalog_is_seen_by_the_next_request(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs, engine: AsyncEngine
) -> None:
    account = await catalogs.account("primary")
    deployment = await catalogs.deployment("fast-small", account)
    await catalogs.alias("fast", deployment)

    before = await store.catalog(PROJECT)
    async with engine.begin() as c:
        await c.execute(
            sa.update(deployments).where(deployments.c.id == deployment).values(enabled=False)
        )
        await c.execute(
            sa.update(provider_accounts)
            .where(provider_accounts.c.id == account)
            .values(secret_sealed=b"rotated")
        )
    after = await store.catalog(PROJECT)

    assert before.candidates["fast"].enabled is True
    assert after.candidates["fast"].enabled is False
    called = after.get("fast")
    assert called is not None
    assert called.sealed_credential == b"rotated"


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def count_catalog_reads(engine: AsyncEngine) -> list[str]:
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        if "FROM model_aliases JOIN alias_deployments" in statement:
            statements.append(statement)

    return statements


async def disable(engine: AsyncEngine, deployment: uuid.UUID) -> None:
    async with engine.begin() as c:
        await c.execute(
            sa.update(deployments).where(deployments.c.id == deployment).values(enabled=False)
        )


async def test_a_cached_catalog_is_reused_until_its_time_is_up(
    seed: Seeder, engine: AsyncEngine, catalogs: Catalogs
) -> None:
    clock = Clock()
    cached = SqlRoutingStore(engine, RULES, catalog_ttl_seconds=2.0, clock=clock)
    reads = count_catalog_reads(engine)
    deployment = await catalogs.deployment("fast-small", await catalogs.account("primary"))
    await catalogs.alias("fast", deployment)
    await seed.policy("balanced", default=True)

    first = await cached.catalog(PROJECT)
    await disable(engine, deployment)
    clock.now += 1.9
    within = await cached.snapshot(PROJECT, policy_name=None, task_class="general")
    clock.now += 0.1
    after = await cached.catalog(PROJECT)

    assert first.candidates["fast"].enabled is True
    assert within.catalog is first  # the snapshot shares the cached catalog
    assert after.candidates["fast"].enabled is False
    assert len(reads) == 2


async def test_each_project_has_its_own_cached_catalog(
    seed: Seeder, engine: AsyncEngine, catalogs: Catalogs
) -> None:
    await seed.project(OTHER_PROJECT)
    cached = SqlRoutingStore(engine, RULES, catalog_ttl_seconds=2.0, clock=Clock())
    deployment = await catalogs.deployment("shared-model", await catalogs.account("primary"))
    await catalogs.alias("mine", deployment, project_id=PROJECT)
    await catalogs.alias("sibling", deployment, project_id=OTHER_PROJECT)

    mine = await cached.catalog(PROJECT)
    sibling = await cached.catalog(OTHER_PROJECT)
    mine_again = await cached.catalog(PROJECT)

    assert {d.alias for d in mine.deployments} == {"mine"}
    assert {d.alias for d in sibling.deployments} == {"sibling"}
    assert mine_again is mine


async def test_an_expired_catalog_is_not_served_when_the_database_fails(
    seed: Seeder, engine: AsyncEngine, catalogs: Catalogs
) -> None:
    clock = Clock()
    cached = SqlRoutingStore(engine, RULES, catalog_ttl_seconds=2.0, clock=clock)
    await catalogs.alias("fast", await catalogs.deployment("m", await catalogs.account("a")))
    await cached.catalog(PROJECT)

    async with engine.begin() as c:
        await c.execute(sa.text("DROP TABLE alias_deployments"))
    clock.now += 2.0

    with pytest.raises(sa.exc.OperationalError):
        await cached.catalog(PROJECT)
    with pytest.raises(sa.exc.OperationalError):  # the failure left nothing behind
        await cached.catalog(PROJECT)


async def test_the_catalog_cache_is_bounded(
    seed: Seeder, engine: AsyncEngine, catalogs: Catalogs
) -> None:
    third = uuid.UUID(int=0x30)
    cached = SqlRoutingStore(
        engine, RULES, catalog_ttl_seconds=2.0, catalog_cache_size=2, clock=Clock()
    )
    reads = count_catalog_reads(engine)
    for project in (OTHER_PROJECT, third):
        await seed.project(project)
    for project in (PROJECT, OTHER_PROJECT, third):
        await cached.catalog(project)
    assert len(reads) == 3

    await cached.catalog(third)  # still kept
    await cached.catalog(PROJECT)  # the least recently used: dropped, read again

    assert len(reads) == 4


async def test_no_catalog_is_kept_by_default(
    seed: Seeder, engine: AsyncEngine, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    reads = count_catalog_reads(engine)
    await catalogs.alias("fast", await catalogs.deployment("m", await catalogs.account("a")))

    await store.catalog(PROJECT)
    await store.catalog(PROJECT)

    assert len(reads) == 2


async def test_a_catalog_cannot_be_changed_by_a_request(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs
) -> None:
    await catalogs.alias("fast", await catalogs.deployment("m", await catalogs.account("a")))
    catalog = await store.catalog(PROJECT)

    with pytest.raises(TypeError):
        catalog.candidates["other"] = catalog.candidates["fast"]  # type: ignore[index]
    with pytest.raises(TypeError):
        catalog.governance["other"] = catalog.governance_of("fast")  # type: ignore[index]


# --- canaries ---------------------------------------------------------------------------------


async def add_canary(
    engine: AsyncEngine,
    baseline: uuid.UUID,
    candidate: uuid.UUID,
    *,
    checked_seconds_ago: float | None = 5,
    status: str = "running",
    project_id: uuid.UUID = PROJECT,
) -> uuid.UUID:
    canary_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with engine.begin() as c:
        policy_id = (
            await c.execute(
                sa.select(routing_policy_versions.c.policy_id).where(
                    routing_policy_versions.c.id == baseline
                )
            )
        ).scalar_one()
        await c.execute(
            sa.insert(policy_canaries).values(
                id=canary_id,
                project_id=project_id,
                policy_id=policy_id,
                baseline_version_id=baseline,
                candidate_version_id=candidate,
                percent=10,
                status=status,
                checked_at=None
                if checked_seconds_ago is None
                else now - timedelta(seconds=checked_seconds_ago),
            )
        )
    return canary_id


@pytest.mark.parametrize("named", [True, False])
async def test_a_watched_canary_comes_with_the_served_policy(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine, named: bool
) -> None:
    one, two = await seed.policy("main", versions=2, default=True)
    canary_id = await add_canary(engine, one, two)

    snapshot = await store.snapshot(
        PROJECT, policy_name="main" if named else None, task_class="general"
    )

    assert snapshot.served is not None
    assert snapshot.served.ref.version_id == one
    assert snapshot.canary is not None
    assert snapshot.canary.canary_id == canary_id
    assert snapshot.canary.percent == 10
    assert snapshot.canary.candidate.ref.version_id == two
    assert snapshot.canary.candidate.ref.version == 2
    assert snapshot.canary.candidate.ref.name == "main"


@pytest.mark.parametrize("checked", [None, 121])
async def test_a_canary_nobody_watches_is_not_served(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine, checked: float | None
) -> None:
    one, two = await seed.policy("main", versions=2, default=True)
    await add_canary(engine, one, two, checked_seconds_ago=checked)

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.served is not None
    assert snapshot.canary is None


async def test_an_ended_canary_is_not_served(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    one, two = await seed.policy("main", versions=2, default=True)
    await add_canary(engine, one, two, status="rolled_back")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.canary is None


async def test_moving_the_policy_ends_a_canary_on_the_next_request(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    one, two, three = await seed.policy("main", versions=3, default=True)
    await add_canary(engine, one, two)
    await seed.activate("main", three)

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.served is not None
    assert snapshot.served.ref.version_id == three
    assert snapshot.canary is None  # its baseline is no longer what is in force


async def test_a_canary_is_only_its_own_policys(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    one, two = await seed.policy("main", versions=2, default=True)
    await seed.policy("other")
    await add_canary(engine, one, two)

    snapshot = await store.snapshot(PROJECT, policy_name="other", task_class="general")

    assert snapshot.canary is None


async def test_an_unreadable_candidate_leaves_the_policy_in_force(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    one, two = await seed.policy("main", versions=2, default=True)
    await add_canary(engine, one, two)
    async with engine.begin() as c:
        await c.execute(
            sa.update(routing_policy_versions)
            .where(routing_policy_versions.c.id == two)
            .values(document={"name": "main"})
        )

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.served is not None
    assert snapshot.canary is None


async def test_a_canary_costs_no_extra_round_trip(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    one, two = await seed.policy("main", versions=2, default=True)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    async def round_trips() -> int:
        await store.snapshot(PROJECT, policy_name=None, task_class="general")
        statements.clear()  # the documents are cached now
        await store.snapshot(PROJECT, policy_name=None, task_class="general")
        return len(statements)

    without = await round_trips()
    await add_canary(engine, one, two)

    assert await round_trips() == without


# --- live shadow approvals ---------------------------------------------------------------------


async def approve(
    engine: AsyncEngine, version_id: uuid.UUID, *, hours: float = 1, project_id: uuid.UUID = PROJECT
) -> uuid.UUID:
    config_id = uuid.uuid4()
    async with engine.begin() as c:
        await c.execute(
            sa.insert(live_shadow_configs).values(
                project_id=project_id,
                id=config_id,
                policy_version_id=version_id,
                sample_percent=20,
                daily_limit_usd=Decimal("2.50"),
                expires_at=datetime.now(UTC) + timedelta(hours=hours),
            )
        )
    return config_id


async def test_an_approval_comes_with_the_shadow_version_it_names(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    await seed.policy("main", default=True)
    (version,) = await seed.policy("shadow", active=None)
    await seed.shadow(version)
    config_id = await approve(engine, version)

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.live_shadow is not None
    assert snapshot.live_shadow.config_id == config_id
    assert snapshot.live_shadow.sample_percent == 20
    assert snapshot.live_shadow.daily_limit_usd == Decimal("2.5")


@pytest.mark.parametrize("case", ["another version", "expired", "another project", "none"])
async def test_a_shadow_version_nobody_approved_is_observed_only(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine, case: str
) -> None:
    await seed.policy("main", default=True)
    one, two = await seed.policy("shadow", versions=2, active=None)
    await seed.shadow(two)
    if case == "another version":
        await approve(engine, one)
    elif case == "expired":
        await approve(engine, two, hours=-1)
    elif case == "another project":
        await approve(engine, two, project_id=OTHER_PROJECT)

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.shadow is not None
    assert snapshot.shadow.ref.version_id == two
    assert snapshot.live_shadow is None


# --- readiness ------------------------------------------------------------------------------------


async def test_ping_needs_the_routing_tables(tmp_path: Path) -> None:
    bare = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'bare.sqlite').as_posix()}")
    try:
        assert await SqlRoutingStore(bare, RULES).ping() is False  # not migrated
        async with bare.begin() as connection:
            await connection.run_sync(metadata.create_all)
        assert await SqlRoutingStore(bare, RULES).ping() is True
    finally:
        await bare.dispose()


async def test_the_routing_store_reads_without_a_transaction(engine: AsyncEngine) -> None:
    """A transaction's ROLLBACK costs a round trip, and psycopg then forgets the statements
    it prepared on that connection (ADR 0045). The readiness probe runs every few seconds."""
    levels: set[Any] = set()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(connection: sa.Connection, *_: Any) -> None:
        levels.add(connection.get_execution_options().get("isolation_level"))

    store = SqlRoutingStore(engine, RULES)
    assert await store.ping() is True
    await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert levels == {"AUTOCOMMIT"}


# --- Tenax Lab: the state with no policy ---------------------------------------------------


async def test_lab_state_holds_the_catalog_and_evidence_per_task_class(
    seed: Seeder, store: SqlRoutingStore, catalogs: Catalogs, engine: AsyncEngine
) -> None:
    account = await catalogs.account("primary")
    await catalogs.alias("fast", await catalogs.deployment("fast-small", account))
    tickets = await add_set(engine, "tickets", "classify", version=3)
    await add_result(engine, tickets, FAST_ID, rate="0.97", set_version=3)

    state = await store.lab_state(ORG, PROJECT, ["general", "classify", "classify"])

    assert state is not None
    assert state.catalog.get("fast") is not None
    assert sorted(state.evidence) == ["classify", "general"]
    assert set(state.evidence["classify"].evaluation_sets) == {"tickets"}
    assert [r.pass_rate for r in state.evidence["classify"].quality_results] == [Decimal("0.97")]
    assert state.evidence["general"].quality_results == ()
    assert state.budget_remaining_usd is None  # no hard budget


async def test_lab_state_needs_no_policy(seed: Seeder, store: SqlRoutingStore) -> None:
    state = await store.lab_state(ORG, PROJECT, ["general"])

    assert state is not None
    assert state.catalog.deployments == ()


async def test_lab_state_of_another_organizations_project_is_none(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    assert await store.lab_state(OTHER_ORG, PROJECT, ["general"]) is None
    assert await store.lab_state(ORG, uuid.uuid4(), ["general"]) is None
