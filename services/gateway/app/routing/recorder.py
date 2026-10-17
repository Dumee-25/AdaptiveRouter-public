"""Recording decisions and usage without touching the response path.

Everything here is best effort and off the request: a handler *submits* an item
and moves on. Items go through a bounded queue to one worker, so a slow or
failing database can neither delay a response nor grow memory without limit.
When the queue is full the new item is dropped and counted; that is the right
trade, because the alternative is blocking or failing a request over telemetry.

Four kinds of item:

- ``ServedDecision``: why the request went where it did (SPEC.md section 7.7).
- ``ShadowEvaluation``: compute, then store, what the project's shadow policy
  would have chosen (observe mode, SPEC.md section 7.10). It is evaluated here,
  not in the handler, so it never delays the served request, and it makes no
  upstream call.
- ``OutputObservation``: one completed request's reported output tokens, which
  feed the rolling average the output-token rule uses (SPEC.md section 7.4).
- ``KeyUsage``: a virtual key was accepted, for the key list's "last used". It is
  coalesced to about one write a minute per key, so a busy key costs almost nothing.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID, uuid4

import sqlalchemy as sa
from adaptive_router import RoutingInputs, decide
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.tables import virtual_api_keys
from app.routing.snapshot import PolicyRef
from app.routing.tables import (
    AGGREGATE_DEPLOYMENT_ID,
    output_token_stats,
    routing_decisions,
    shadow_decisions,
)

logger = logging.getLogger("tenax.gateway.recorder")

# The rolling average weighs roughly the last STATS_WINDOW observations: the
# count stops growing there, so the average keeps adapting.
STATS_WINDOW = 1000

# A key's "last used" is written at most this often per key (approximate by design).
KEY_USAGE_INTERVAL_SECONDS = 60.0
# Bounds the memory spent remembering when each key was last written.
KEY_USAGE_MAX_TRACKED = 10_000


@dataclass(frozen=True, slots=True)
class ServedDecision:
    route_id: UUID
    request_id: str
    org_id: UUID
    project_id: UUID
    policy_version_id: UUID
    task_class: str
    strategy: str
    selected_alias: str | None
    # The deployment the alias resolved to at decision time (a record, not a reference).
    selected_deployment_id: UUID | None
    reason: str
    schema_version: int
    # Decision.to_dict(): every number the engine computed, as of decision time.
    explanation: dict[str, Any]
    margin: dict[str, Any] | None
    evaluation_ms: float


@dataclass(frozen=True, slots=True)
class ShadowEvaluation:
    request_id: str
    org_id: UUID
    project_id: UUID
    served_alias: str | None
    served_deployment_id: UUID | None
    policy: PolicyRef
    inputs: RoutingInputs
    # alias -> the deployment each resolved to in the snapshot, to record which was meant.
    deployment_ids: Mapping[str, UUID]


@dataclass(frozen=True, slots=True)
class ShadowDecisionRecord:
    request_id: str
    org_id: UUID
    project_id: UUID
    shadow_policy_version_id: UUID
    would_select_alias: str | None
    would_select_deployment_id: UUID | None
    served_alias: str | None
    served_deployment_id: UUID | None
    explanation: dict[str, Any]
    # Estimates for the shadow route, which was never executed.
    estimated_cost_usd: Decimal | None
    predicted_latency_ms: int | None
    evaluation_ms: float


@dataclass(frozen=True, slots=True)
class OutputObservation:
    org_id: UUID
    project_id: UUID
    task_class: str
    # The deployment that produced the output: evidence follows the model, not its alias.
    deployment_id: UUID
    output_tokens: int


@dataclass(frozen=True, slots=True)
class KeyUsage:
    key_id: UUID
    at: datetime


Item = ServedDecision | ShadowEvaluation | OutputObservation | KeyUsage


class DecisionWriter(Protocol):
    async def write_served(self, record: ServedDecision) -> None: ...

    async def write_shadow(self, record: ShadowDecisionRecord) -> None: ...

    async def observe_output(self, observation: OutputObservation) -> None: ...

    async def touch_key(self, usage: KeyUsage) -> None: ...


class DecisionRecorder:
    def __init__(
        self,
        writer: DecisionWriter,
        *,
        queue_size: int = 1000,
        flush_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._writer = writer
        self._clock = clock
        self._last_key_note: dict[UUID, float] = {}
        self._queue: asyncio.Queue[Item] = asyncio.Queue(maxsize=queue_size)
        self._flush_seconds = flush_seconds
        self._worker: asyncio.Task[None] | None = None
        self._closing = False
        self.dropped = 0
        self.failed = 0

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="decision-recorder")

    def submit(self, item: Item) -> bool:
        """Queue an item. Never blocks and never raises; False means it was dropped."""
        if self._closing or self._worker is None:
            self.dropped += 1
            return False
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped += 1
            # One line per power of ten, so an overload is visible without being a flood.
            if self.dropped in (1, 10, 100, 1000) or self.dropped % 10_000 == 0:
                logger.warning("decision recorder is full; %d items dropped so far", self.dropped)
            return False
        return True

    def note_key_use(self, key_id: UUID) -> None:
        """A key was just accepted. Queued at most once an interval per key; never blocks."""
        now = self._clock()
        last = self._last_key_note.get(key_id)
        if last is not None and now - last < KEY_USAGE_INTERVAL_SECONDS:
            return
        if len(self._last_key_note) >= KEY_USAGE_MAX_TRACKED:
            self._last_key_note.clear()  # forgetting only means one extra write per key
        # Remembered only if it was queued, so a full queue is retried by the next request.
        if self.submit(KeyUsage(key_id=key_id, at=datetime.now(UTC))):
            self._last_key_note[key_id] = now

    async def drain(self) -> None:
        """Wait until everything queued so far has been written (or has failed)."""
        await self._queue.join()

    async def aclose(self) -> None:
        """Stop accepting items and give the queue a bounded time to drain."""
        self._closing = True
        worker = self._worker
        if worker is None:
            return
        try:
            async with asyncio.timeout(self._flush_seconds):
                await self._queue.join()
        except TimeoutError:
            logger.warning("decision recorder stopped with %d items unwritten", self._queue.qsize())
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                await self._handle(item)
            except Exception as exc:  # recording must never take the worker down
                self.failed += 1
                logger.warning(
                    "recording a %s failed (%s)", type(item).__name__, type(exc).__name__
                )
            finally:
                self._queue.task_done()

    async def _handle(self, item: Item) -> None:
        if isinstance(item, ServedDecision):
            await self._writer.write_served(item)
        elif isinstance(item, OutputObservation):
            await self._writer.observe_output(item)
        elif isinstance(item, KeyUsage):
            await self._writer.touch_key(item)
        else:
            decision = decide(item.inputs)
            selected = decision.candidate(decision.selected) if decision.selected else None
            await self._writer.write_shadow(
                ShadowDecisionRecord(
                    request_id=item.request_id,
                    org_id=item.org_id,
                    project_id=item.project_id,
                    shadow_policy_version_id=item.policy.version_id,
                    would_select_alias=decision.selected,
                    would_select_deployment_id=(
                        item.deployment_ids.get(decision.selected) if decision.selected else None
                    ),
                    served_alias=item.served_alias,
                    served_deployment_id=item.served_deployment_id,
                    explanation=decision.to_dict(policy_version=item.policy.version),
                    estimated_cost_usd=None if selected is None else selected.estimated_cost_usd,
                    predicted_latency_ms=None
                    if selected is None
                    else selected.predicted_latency_ms,
                    evaluation_ms=decision.evaluation_ms,
                )
            )


def new_route_id() -> UUID:
    return uuid4()


class SqlDecisionWriter:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def write_served(self, record: ServedDecision) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.insert(routing_decisions).values(
                    id=record.route_id,
                    request_id=record.request_id,
                    org_id=record.org_id,
                    project_id=record.project_id,
                    policy_version_id=record.policy_version_id,
                    task_class=record.task_class,
                    strategy=record.strategy,
                    selected_alias=record.selected_alias,
                    selected_deployment_id=record.selected_deployment_id,
                    reason=record.reason,
                    schema_version=record.schema_version,
                    candidate_snapshot=record.explanation,
                    margin=record.margin,
                    evaluation_ms=Decimal(f"{record.evaluation_ms:.3f}"),
                    created_at=datetime.now(UTC),
                )
            )

    async def write_shadow(self, record: ShadowDecisionRecord) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.insert(shadow_decisions).values(
                    id=uuid4(),
                    request_id=record.request_id,
                    org_id=record.org_id,
                    project_id=record.project_id,
                    shadow_policy_version_id=record.shadow_policy_version_id,
                    would_select_alias=record.would_select_alias,
                    would_select_deployment_id=record.would_select_deployment_id,
                    served_alias=record.served_alias,
                    served_deployment_id=record.served_deployment_id,
                    candidate_snapshot=record.explanation,
                    estimated_cost_usd=record.estimated_cost_usd,
                    predicted_latency_ms=record.predicted_latency_ms,
                    evaluation_ms=Decimal(f"{record.evaluation_ms:.3f}"),
                    created_at=datetime.now(UTC),
                )
            )

    async def touch_key(self, usage: KeyUsage) -> None:
        keys = virtual_api_keys
        async with self._engine.begin() as connection:
            # Only ever forwards in time, so a late write cannot move it back.
            await connection.execute(
                sa.update(keys)
                .where(
                    keys.c.id == usage.key_id,
                    sa.or_(keys.c.last_used_at.is_(None), keys.c.last_used_at < usage.at),
                )
                .values(last_used_at=usage.at)
            )

    async def observe_output(self, observation: OutputObservation) -> None:
        insert = postgresql.insert if self._engine.dialect.name == "postgresql" else sqlite.insert
        table = output_token_stats
        now = datetime.now(UTC)

        async with self._engine.begin() as connection:
            # The task-class aggregate and the deployment's own row.
            for deployment_id in (AGGREGATE_DEPLOYMENT_ID, observation.deployment_id):
                statement = insert(table).values(
                    project_id=observation.project_id,
                    task_class=observation.task_class,
                    deployment_id=deployment_id,
                    org_id=observation.org_id,
                    sample_count=1,
                    rolling_average=Decimal(observation.output_tokens),
                    updated_at=now,
                )
                # Evaluated in the database against the existing row, so concurrent
                # gateways do not lose updates.
                count = sa.case(
                    (table.c.sample_count + 1 > STATS_WINDOW, STATS_WINDOW),
                    else_=table.c.sample_count + 1,
                )
                statement = statement.on_conflict_do_update(
                    index_elements=[
                        table.c.project_id,
                        table.c.task_class,
                        table.c.deployment_id,
                    ],
                    set_={
                        "sample_count": count,
                        "rolling_average": table.c.rolling_average
                        + (statement.excluded.rolling_average - table.c.rolling_average)
                        / sa.cast(count, sa.Float),
                        "updated_at": now,
                    },
                )
                await connection.execute(statement)
