"""Recording decisions and usage without touching the response path.

Everything here is best effort and off the request: a handler *submits* an item
and moves on. Items go through a bounded queue to one worker, so a slow or
failing database can neither delay a response nor grow memory without limit.
When the queue is full the new item is dropped and counted; that is the right
trade, because the alternative is blocking or failing a request over telemetry.

Three kinds of item (the served decision is not one of them: it is written with
the request's ledger row, ``app/routing/decision_record.py``):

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
import functools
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
    shadow_decisions,
)
from app.writes import Writer, insert_row

logger = logging.getLogger("tenax.gateway.recorder")

# The rolling average weighs roughly the last STATS_WINDOW observations: the
# count stops growing there, so the average keeps adapting.
STATS_WINDOW = 1000

# A key's "last used" is written at most this often per key (approximate by design).
KEY_USAGE_INTERVAL_SECONDS = 60.0
# Bounds the memory spent remembering when each key was last written.
KEY_USAGE_MAX_TRACKED = 10_000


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


Item = ShadowEvaluation | OutputObservation | KeyUsage


class DecisionWriter(Protocol):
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
        if isinstance(item, OutputObservation):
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
    """Each item is one statement, committed by itself, built once: this work shares the
    event loop with the requests (ADR 0045)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._writer = Writer(engine)
        self._single = engine.execution_options(isolation_level="AUTOCOMMIT")
        self._dialect = engine.dialect.name

    async def write_shadow(self, record: ShadowDecisionRecord) -> None:
        await self._writer.commit(
            insert_row(
                shadow_decisions,
                {
                    "id": uuid4(),
                    "request_id": record.request_id,
                    "org_id": record.org_id,
                    "project_id": record.project_id,
                    "shadow_policy_version_id": record.shadow_policy_version_id,
                    "would_select_alias": record.would_select_alias,
                    "would_select_deployment_id": record.would_select_deployment_id,
                    "served_alias": record.served_alias,
                    "served_deployment_id": record.served_deployment_id,
                    "candidate_snapshot": record.explanation,
                    "estimated_cost_usd": record.estimated_cost_usd,
                    "predicted_latency_ms": record.predicted_latency_ms,
                    "evaluation_ms": Decimal(f"{record.evaluation_ms:.3f}"),
                    "created_at": datetime.now(UTC),
                },
            )
        )

    async def touch_key(self, usage: KeyUsage) -> None:
        keys = virtual_api_keys
        async with self._single.connect() as connection:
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
        async with self._single.connect() as connection:
            await connection.execute(
                _observe_statement(self._dialect, STATS_WINDOW),
                {
                    "observed_project_id": observation.project_id,
                    "observed_task_class": observation.task_class,
                    "observed_aggregate_id": AGGREGATE_DEPLOYMENT_ID,
                    "observed_deployment_id": observation.deployment_id,
                    "observed_org_id": observation.org_id,
                    "observed_tokens": Decimal(observation.output_tokens),
                    "observed_at": datetime.now(UTC),
                },
            )


@functools.cache
def _observe_statement(dialect: str, window: int) -> Any:
    """Add one observation to the task-class aggregate and to the deployment's own row."""
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    table = output_token_stats

    def row(deployment: str) -> dict[str, Any]:
        return {
            "project_id": sa.bindparam("observed_project_id", type_=sa.Uuid),
            "task_class": sa.bindparam("observed_task_class", type_=sa.String),
            "deployment_id": sa.bindparam(deployment, type_=sa.Uuid),
            "org_id": sa.bindparam("observed_org_id", type_=sa.Uuid),
            "sample_count": sa.literal_column("1", sa.Integer),
            "rolling_average": sa.bindparam("observed_tokens", type_=table.c.rolling_average.type),
            "updated_at": sa.bindparam("observed_at", type_=table.c.updated_at.type),
        }

    # The aggregate first, in every gateway, so two never wait for each other's row.
    statement = insert(table).values([row("observed_aggregate_id"), row("observed_deployment_id")])
    # Evaluated in the database against the existing row, so concurrent gateways do not
    # lose updates.
    count = sa.case(
        (table.c.sample_count + 1 > window, window),
        else_=table.c.sample_count + 1,
    )
    return statement.on_conflict_do_update(
        index_elements=[table.c.project_id, table.c.task_class, table.c.deployment_id],
        set_={
            "sample_count": count,
            "rolling_average": table.c.rolling_average
            + (statement.excluded.rolling_average - table.c.rolling_average)
            / sa.cast(count, sa.Float),
            "updated_at": statement.excluded.updated_at,
        },
    )
