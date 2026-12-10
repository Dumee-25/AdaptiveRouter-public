"""The decision recorder and its SQL writer: best effort, bounded, and never in the way."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from adaptive_router import RoutingInputs, RoutingRequest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import app.routing.recorder as recorder_module
from app.auth.tables import metadata, virtual_api_keys
from app.routing.recorder import (
    KEY_USAGE_INTERVAL_SECONDS,
    DecisionRecorder,
    KeyUsage,
    OutputObservation,
    ServedDecision,
    ShadowEvaluation,
    SqlDecisionWriter,
)
from app.routing.snapshot import PolicyRef
from app.routing.tables import (
    AGGREGATE_DEPLOYMENT_ID,
    output_token_stats,
    routing_decisions,
    shadow_decisions,
)
from tests.conftest import (
    RecordingWriter,
    candidate_for,
    loaded,
    make_deployment,
    policy_document,
)

pytestmark = pytest.mark.anyio

ORG = uuid.UUID(int=1)
PROJECT = uuid.UUID(int=2)
FAST_ID = uuid.UUID(int=0xFA57)
CHEAP_ID = uuid.UUID(int=0xC4EA)


def served(request_id: str = "req_1", **overrides: Any) -> ServedDecision:
    values: dict[str, Any] = {
        "route_id": uuid.uuid4(),
        "request_id": request_id,
        "org_id": ORG,
        "project_id": PROJECT,
        "policy_version_id": uuid.uuid4(),
        "task_class": "classify",
        "strategy": "weighted",
        "selected_alias": "fast",
        "selected_deployment_id": FAST_ID,
        "reason": "HIGHEST_ELIGIBLE_WEIGHTED_SCORE",
        "schema_version": 1,
        "explanation": {"selected_deployment": "fast", "candidates": [{"deployment": "fast"}]},
        "margin": {"runner_up_deployment": "cheap", "score_margin": 0.0625},
        "evaluation_ms": 0.1234,
    }
    return ServedDecision(**{**values, **overrides})


def observation(
    tokens: int, deployment_id: uuid.UUID = FAST_ID, task_class: str = "classify"
) -> OutputObservation:
    return OutputObservation(ORG, PROJECT, task_class, deployment_id, tokens)


def shadow_job(request_id: str = "req_1") -> ShadowEvaluation:
    a, b = make_deployment("a"), make_deployment("b")
    policy = loaded(policy_document(["a", "b"], name="shadow", routing=_cheapest(["a", "b"])))
    inputs = RoutingInputs(
        request=RoutingRequest(task_class="general", input_chars=400),
        policy=policy.document,
        candidates={"a": candidate_for(a), "b": candidate_for(b)},
    )
    return ShadowEvaluation(
        request_id=request_id,
        org_id=ORG,
        project_id=PROJECT,
        served_alias="b",
        served_deployment_id=CHEAP_ID,
        policy=policy.ref,
        inputs=inputs,
        deployment_ids={"a": FAST_ID, "b": CHEAP_ID},
    )


def _cheapest(aliases: list[str]) -> dict[str, Any]:
    return {
        "strategy": "lowest_estimated_cost",
        "allowed_model_aliases": aliases,
        "output_token_estimate": {
            "source": "rolling_average",
            "min_samples": 5,
            "default_output_tokens": 100,
            "max_output_tokens_bound": 1024,
        },
    }


# --- the queue ---------------------------------------------------------------------------


async def test_items_are_written_in_the_order_they_were_submitted() -> None:
    writer = RecordingWriter()
    recorder = DecisionRecorder(writer, queue_size=10)
    recorder.start()

    for number in range(3):
        assert recorder.submit(served(f"req_{number}")) is True
    await recorder.drain()
    await recorder.aclose()

    assert [r.request_id for r in writer.served] == ["req_0", "req_1", "req_2"]


async def test_a_full_queue_sheds_new_items_and_counts_them() -> None:
    gate = asyncio.Event()

    class Slow(RecordingWriter):
        async def write_served(self, record: ServedDecision) -> None:
            await gate.wait()
            await super().write_served(record)

    writer = Slow()
    recorder = DecisionRecorder(writer, queue_size=2)
    recorder.start()

    # Submitted back to back, so the worker has not run yet: the queue takes two
    # and the rest are shed immediately rather than waiting for room.
    accepted = [recorder.submit(served(f"req_{n}")) for n in range(6)]

    assert accepted == [True, True, False, False, False, False]
    assert recorder.dropped == 4
    gate.set()
    await recorder.drain()
    await recorder.aclose()
    assert [r.request_id for r in writer.served] == ["req_0", "req_1"]


async def test_a_failing_write_is_counted_and_does_not_stop_the_worker() -> None:
    writer = RecordingWriter()
    recorder = DecisionRecorder(writer, queue_size=10)
    recorder.start()

    writer.fail = True
    recorder.submit(served("req_lost"))
    await recorder.drain()
    writer.fail = False
    recorder.submit(served("req_kept"))
    await recorder.drain()
    await recorder.aclose()

    assert recorder.failed == 1
    assert [r.request_id for r in writer.served] == ["req_kept"]


async def test_nothing_is_accepted_before_start_or_after_close() -> None:
    recorder = DecisionRecorder(RecordingWriter(), queue_size=4)
    assert recorder.submit(served()) is False  # not started

    recorder.start()
    await recorder.aclose()

    assert recorder.submit(served()) is False
    assert recorder.dropped == 2


async def test_close_gives_queued_items_a_chance_then_gives_up() -> None:
    class Stuck(RecordingWriter):
        async def write_served(self, record: ServedDecision) -> None:
            await asyncio.sleep(3600)

    recorder = DecisionRecorder(Stuck(), queue_size=4, flush_seconds=0.05)
    recorder.start()
    recorder.submit(served())

    async with asyncio.timeout(2):
        await recorder.aclose()  # does not hang on a database that never answers


async def test_a_shadow_evaluation_is_computed_by_the_worker() -> None:
    writer = RecordingWriter()
    recorder = DecisionRecorder(writer, queue_size=4)
    recorder.start()

    recorder.submit(shadow_job("req_9"))
    await recorder.drain()
    await recorder.aclose()

    assert len(writer.shadow) == 1
    record = writer.shadow[0]
    assert record.request_id == "req_9"
    assert record.served_alias == "b"
    assert record.would_select_alias == "a"  # equal prices: ties go to the alias order
    assert record.estimated_cost_usd is not None
    assert record.predicted_latency_ms is not None
    assert record.explanation["policy"]["name"] == "shadow"


# --- the SQL writer ------------------------------------------------------------------------------


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'record.sqlite').as_posix()}")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    yield created
    await created.dispose()


async def rows(engine: AsyncEngine, table: sa.Table) -> list[Any]:
    async with engine.connect() as connection:
        return list((await connection.execute(sa.select(table))).all())


async def test_a_served_decision_is_stored_with_its_explanation(engine: AsyncEngine) -> None:
    writer = SqlDecisionWriter(engine)
    record = served()

    await writer.write_served(record)

    (row,) = await rows(engine, routing_decisions)
    assert row.id == record.route_id
    assert row.request_id == "req_1"
    assert (row.org_id, row.project_id) == (ORG, PROJECT)
    assert row.policy_version_id == record.policy_version_id
    assert (row.strategy, row.selected_alias) == ("weighted", "fast")
    assert row.selected_deployment_id == FAST_ID
    assert row.reason == "HIGHEST_ELIGIBLE_WEIGHTED_SCORE"
    assert row.candidate_snapshot["candidates"] == [{"deployment": "fast"}]
    assert row.margin == {"runner_up_deployment": "cheap", "score_margin": 0.0625}
    assert Decimal(row.evaluation_ms) == Decimal("0.123")
    assert row.created_at is not None


async def test_a_refusal_is_stored_without_a_selection(engine: AsyncEngine) -> None:
    await SqlDecisionWriter(engine).write_served(
        served(selected_alias=None, reason="NO_ELIGIBLE_CANDIDATE", margin=None)
    )

    (row,) = await rows(engine, routing_decisions)
    assert row.selected_alias is None
    assert row.margin is None


async def test_a_shadow_decision_is_stored_as_an_estimate(engine: AsyncEngine) -> None:
    recorder = DecisionRecorder(SqlDecisionWriter(engine), queue_size=4)
    recorder.start()

    recorder.submit(shadow_job("req_5"))
    await recorder.drain()
    await recorder.aclose()

    (row,) = await rows(engine, shadow_decisions)
    assert row.request_id == "req_5"
    assert (row.would_select_alias, row.served_alias) == ("a", "b")
    assert (row.would_select_deployment_id, row.served_deployment_id) == (FAST_ID, CHEAP_ID)
    assert row.estimated_cost_usd is not None
    assert row.predicted_latency_ms is not None
    assert row.candidate_snapshot["strategy"] == "lowest_estimated_cost"


async def test_output_observations_keep_a_running_average(engine: AsyncEngine) -> None:
    writer = SqlDecisionWriter(engine)

    for tokens in (100, 200, 300):
        await writer.observe_output(observation(tokens, FAST_ID))
    await writer.observe_output(observation(500, CHEAP_ID))

    by_id = {r.deployment_id: r for r in await rows(engine, output_token_stats)}
    assert (by_id[FAST_ID].sample_count, Decimal(by_id[FAST_ID].rolling_average)) == (
        3,
        Decimal("200"),
    )
    assert by_id[CHEAP_ID].sample_count == 1
    # the task-class aggregate sees every deployment: (100 + 200 + 300 + 500) / 4
    aggregate = by_id[AGGREGATE_DEPLOYMENT_ID]
    assert (aggregate.sample_count, Decimal(aggregate.rolling_average)) == (4, Decimal("275"))


async def test_the_average_keeps_adapting_once_the_window_is_full(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorder_module, "STATS_WINDOW", 3)
    writer = SqlDecisionWriter(engine)

    for tokens in (10, 20, 30, 40, 50):
        await writer.observe_output(observation(tokens))

    (row,) = [r for r in await rows(engine, output_token_stats) if r.deployment_id == FAST_ID]
    assert row.sample_count == 3  # capped, so new observations keep their weight
    # 10 -> 15 -> 20 -> 26.667 -> 34.444
    assert abs(float(row.rolling_average) - 34.444) < 0.01


async def test_statistics_are_per_task_class(engine: AsyncEngine) -> None:
    writer = SqlDecisionWriter(engine)

    await writer.observe_output(observation(100, task_class="classify"))
    await writer.observe_output(observation(900, task_class="summarize"))

    averages = {
        (r.task_class, r.deployment_id): Decimal(r.rolling_average)
        for r in await rows(engine, output_token_stats)
    }
    assert averages[("classify", AGGREGATE_DEPLOYMENT_ID)] == Decimal("100")
    assert averages[("summarize", AGGREGATE_DEPLOYMENT_ID)] == Decimal("900")


def test_policy_refs_are_value_objects() -> None:
    ref = PolicyRef(uuid.uuid4(), uuid.uuid4(), "p", 1, "h")
    assert ref == PolicyRef(ref.policy_id, ref.version_id, "p", 1, "h")


# --- key usage ("last used") -------------------------------------------------------------------


class Ticker:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_a_key_use_is_queued_at_most_once_an_interval() -> None:
    ticker = Ticker()
    writer = RecordingWriter()
    recorder = DecisionRecorder(writer, queue_size=10, clock=ticker)
    recorder.start()
    busy, quiet = uuid.uuid4(), uuid.uuid4()

    for _ in range(50):  # a busy key costs one write, not fifty
        recorder.note_key_use(busy)
    recorder.note_key_use(quiet)
    await recorder.drain()
    assert sorted(u.key_id.int for u in writer.key_usage) == sorted([busy.int, quiet.int])

    ticker.now += KEY_USAGE_INTERVAL_SECONDS - 1
    recorder.note_key_use(busy)
    await recorder.drain()
    assert len(writer.key_usage) == 2  # still inside the interval

    ticker.now += 2
    recorder.note_key_use(busy)
    await recorder.drain()
    await recorder.aclose()
    assert [u.key_id for u in writer.key_usage].count(busy) == 2
    assert all(u.at.tzinfo is not None for u in writer.key_usage)


async def test_a_dropped_key_use_is_retried_by_the_next_request() -> None:
    gate = asyncio.Event()

    class Gated(RecordingWriter):
        async def write_served(self, record: ServedDecision) -> None:
            await gate.wait()
            await super().write_served(record)

    writer = Gated()
    recorder = DecisionRecorder(writer, queue_size=1, clock=Ticker())
    recorder.start()
    key = uuid.uuid4()
    recorder.submit(served("req_a"))  # the worker takes this and waits on the gate...
    await asyncio.sleep(0)
    recorder.submit(served("req_b"))  # ...so this one fills the queue

    recorder.note_key_use(key)  # no room: dropped, and not remembered as written
    gate.set()
    await recorder.drain()
    assert writer.key_usage == []

    recorder.note_key_use(key)  # the same instant: it is tried again, not suppressed
    await recorder.drain()
    await recorder.aclose()
    assert [u.key_id for u in writer.key_usage] == [key]


async def test_tracking_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recorder_module, "KEY_USAGE_MAX_TRACKED", 3)
    recorder = DecisionRecorder(RecordingWriter(), queue_size=100, clock=Ticker())
    recorder.start()

    for _ in range(10):
        recorder.note_key_use(uuid.uuid4())
    await recorder.drain()
    await recorder.aclose()

    assert len(recorder._last_key_note) <= 3


async def test_the_sql_writer_moves_last_used_forward_only(engine: AsyncEngine) -> None:
    key_id, absent = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(virtual_api_keys).values(
                id=key_id, org_id=ORG, project_id=PROJECT, key_prefix="tx_test_abcd", key_hash="h"
            )
        )
    writer = SqlDecisionWriter(engine)
    later = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)
    earlier = datetime(2026, 10, 13, 11, 0, tzinfo=UTC)

    await writer.touch_key(KeyUsage(key_id, earlier))
    await writer.touch_key(KeyUsage(key_id, later))
    await writer.touch_key(KeyUsage(key_id, earlier))  # a late write must not move it back
    await writer.touch_key(KeyUsage(absent, later))  # a deleted key is not an error

    (row,) = await rows(engine, virtual_api_keys)
    assert row.last_used_at.replace(tzinfo=UTC) == later
