"""SqlRoutingStore against a real (SQLite) database: pointers, isolation, caching, evidence."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from adaptive_router import PolicyDocument
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth.tables import metadata, projects
from app.routing.store import PolicyDocumentError, SqlRoutingStore
from app.routing.tables import (
    evaluation_sets,
    output_token_stats,
    quality_gate_results,
    routing_policies,
    routing_policy_versions,
)
from tests.conftest import policy_document

pytestmark = pytest.mark.anyio

PROJECT = uuid.UUID(int=0x10)
OTHER_PROJECT = uuid.UUID(int=0x20)
ORG = uuid.UUID(int=0x1)


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'routing.sqlite').as_posix()}")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    yield created
    await created.dispose()


@pytest.fixture
def store(engine: AsyncEngine) -> SqlRoutingStore:
    return SqlRoutingStore(engine)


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
    small = SqlRoutingStore(engine, cache_size=2)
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
    engine: AsyncEngine, set_id: uuid.UUID, alias: str, *, rate: str, set_version: int = 1
) -> None:
    async with engine.begin() as c:
        await c.execute(
            sa.insert(quality_gate_results).values(
                id=uuid.uuid4(),
                evaluation_set_id=set_id,
                evaluation_set_version=set_version,
                deployment_alias=alias,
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
    await add_result(engine, tickets, "fast", rate="0.97", set_version=3)
    await add_result(engine, tickets, "cheap", rate="0.80", set_version=2)  # stale
    await add_result(engine, notes, "fast", rate="0.50")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="classify")

    assert set(snapshot.evaluation_sets) == {"tickets"}
    assert snapshot.evaluation_sets["tickets"].version == 3
    results = {(r.deployment_alias, r.evaluation_set_version): r for r in snapshot.quality_results}
    assert set(results) == {("fast", 3), ("cheap", 2)}
    assert results[("fast", 3)].pass_rate == Decimal("0.97")
    assert results[("fast", 3)].evaluated_at.tzinfo is not None
    assert results[("fast", 3)].sample_count == 200
    assert results[("fast", 3)].evaluation_set == "tickets"


async def test_other_projects_evidence_is_not_read(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    await seed.project(OTHER_PROJECT)
    theirs = await add_set(engine, "tickets", "classify", project_id=OTHER_PROJECT)
    await add_result(engine, theirs, "fast", rate="1.0")

    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="classify")

    assert snapshot.evaluation_sets == {}
    assert snapshot.quality_results == ()


async def test_output_statistics_split_into_deployments_and_the_task_class(
    seed: Seeder, store: SqlRoutingStore, engine: AsyncEngine
) -> None:
    async with engine.begin() as c:
        for alias, count, average in (("", 120, "310.5"), ("fast", 40, "420"), ("cheap", 3, "90")):
            await c.execute(
                sa.insert(output_token_stats).values(
                    project_id=PROJECT,
                    task_class="classify",
                    deployment_alias=alias,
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
                deployment_alias="fast",
                org_id=ORG,
                sample_count=9,
                rolling_average=Decimal("999"),
                updated_at=datetime(2026, 10, 1, tzinfo=UTC),
            )
        )

    stats = (await store.snapshot(PROJECT, policy_name=None, task_class="classify")).output_stats

    assert stats.task_class is not None
    assert (stats.task_class.sample_count, stats.task_class.average) == (120, 310.5)
    assert {a: (s.sample_count, s.average) for a, s in stats.by_deployment.items()} == {
        "fast": (40, 420.0),
        "cheap": (3, 90.0),
    }


async def test_no_evidence_is_an_empty_snapshot_not_an_error(
    seed: Seeder, store: SqlRoutingStore
) -> None:
    snapshot = await store.snapshot(PROJECT, policy_name=None, task_class="general")

    assert snapshot.evaluation_sets == {}
    assert snapshot.quality_results == ()
    assert snapshot.output_stats.by_deployment == {}
    assert snapshot.output_stats.task_class is None


# --- readiness ------------------------------------------------------------------------------------


async def test_ping_needs_the_routing_tables(tmp_path: Path) -> None:
    bare = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'bare.sqlite').as_posix()}")
    try:
        assert await SqlRoutingStore(bare).ping() is False  # not migrated
        async with bare.begin() as connection:
            await connection.run_sync(metadata.create_all)
        assert await SqlRoutingStore(bare).ping() is True
    finally:
        await bare.dispose()
