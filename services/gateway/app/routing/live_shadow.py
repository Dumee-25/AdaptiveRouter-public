"""Live shadow: calling what the shadow policy would have chosen (SPEC.md 7.10, ADR 0048).

Observe mode records the shadow policy's choice and calls nothing. Where an
administrator approved it, a sample of a project's requests is also sent to that
choice, after the served answer is ready and off its path, so the two routes can be
compared on what happened instead of on estimates. The caller never sees the second
answer, and never waits for it.

It is an extra, billed call that shows the request to another model, so each one passes,
in this order, or is recorded as skipped with the reason:

1. The two policies chose different deployments (otherwise there is nothing to learn, and
   nothing is recorded).
2. The *served* policy accepts that deployment for this request, as if the caller had
   named it: region, provider, capability, price, budget, health and quality gates all
   hold. A shadow policy cannot send content where the policy in force would not.
3. The operator listed its host in ``LIVE_SHADOW_ALLOWED_HOSTS``.
4. Its cost upper bound fits what is left of the approval's daily limit. The bound is
   charged in one conditional statement before the call and corrected after it, so
   concurrent gateways cannot overspend, and a crash leaves the bound charged.
5. Deployment admission and the project's budgets, like any other call: it goes through
   ``AttemptRunner``, once, with no retry and no fallback, and is in the ledger with
   ``origin = 'shadow'``.

The request and the served answer are held in memory until the call is made: in a queue of
at most ``QUEUE_SIZE``, for at most ``MAX_WAIT_SECONDS``. What is stored is how the
routes fared, never what was asked or answered. A full queue drops the sample.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID, uuid4

import anyio
import sqlalchemy as sa
from adaptive_router import RoutingRequest, decide, in_sample
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncEngine

from app.errors import GatewayError
from app.execution import attempts, collect, stream
from app.lab.capture import host_of
from app.metering.ledger import Ledger, RequestEnd, RequestStart, RequestStatus
from app.metrics import GatewayMetrics
from app.providers.base import ChatRequest, ProviderAdapter
from app.request_id import new_request_id
from app.routing.service import RoutingService
from app.routing.snapshot import LiveShadowApproval, LoadedPolicy, RoutingSnapshot
from app.routing.tables import live_shadow_days, live_shadow_results

logger = logging.getLogger("tenax.gateway.live_shadow")

# Small on purpose: each item holds a request's content, and each worker one upstream call.
QUEUE_SIZE = 32
WORKERS = 2
# A sample that waited longer than this is dropped rather than kept in memory.
MAX_WAIT_SECONDS = 30.0

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class ServedRoute:
    """How the served request fared. ``answer`` is compared in memory and dropped."""

    alias: str | None
    deployment_id: UUID | None
    succeeded: bool
    # From dispatch to the response (non-streaming) or to the first chunk.
    latency_ms: int | None
    cost_usd: Decimal | None
    cost_uncertain: bool
    answer: str | None = None


@dataclass(frozen=True, slots=True)
class LiveShadowItem:
    """One sampled request. Immutable, and shares the request's own snapshot."""

    request_id: str
    org_id: UUID
    project_id: UUID
    approval: LiveShadowApproval
    snapshot: RoutingSnapshot
    served_policy: LoadedPolicy
    shadow_policy: LoadedPolicy
    features: RoutingRequest
    chat: ChatRequest
    served: ServedRoute
    queued_at: float


@dataclass(frozen=True, slots=True)
class LiveShadowRecord:
    """What is stored: outcomes, identifiers and amounts."""

    org_id: UUID
    project_id: UUID
    config_id: UUID
    policy_version_id: UUID
    request_id: str
    task_class: str
    streamed: bool
    outcome: str  # succeeded | failed | skipped
    served: ServedRoute
    reason: str | None = None
    shadow_request_id: str | None = None
    shadow_alias: str | None = None
    shadow_deployment_id: UUID | None = None
    shadow_latency_ms: int | None = None
    shadow_cost_usd: Decimal | None = None
    shadow_cost_uncertain: bool = False
    answers_match: bool | None = None


def is_sampled(snapshot: RoutingSnapshot, request_id: str) -> bool:
    """Whether an approval covers this request. The same request always gets the same answer."""
    approval = snapshot.live_shadow
    return (
        approval is not None
        and snapshot.shadow is not None
        and in_sample(str(approval.config_id), request_id, percent=approval.sample_percent)
    )


class LiveShadowStore(Protocol):
    async def charge(self, item: LiveShadowItem, *, day: date, amount_usd: Decimal) -> bool: ...

    async def settle(
        self, item: LiveShadowItem, *, day: date, charged_usd: Decimal, cost_usd: Decimal | None
    ) -> None: ...

    async def record(self, record: LiveShadowRecord) -> None: ...


class SqlLiveShadowStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def charge(self, item: LiveShadowItem, *, day: date, amount_usd: Decimal) -> bool:
        """Add a call's upper bound to the day. False when it would pass the daily limit."""
        insert = postgresql.insert if self._engine.dialect.name == "postgresql" else sqlite.insert
        days, now = live_shadow_days, datetime.now(UTC)
        async with self._engine.begin() as connection:
            await connection.execute(
                insert(days)
                .values(
                    project_id=item.project_id,
                    day=day,
                    org_id=item.org_id,
                    spent_usd=ZERO,
                    calls=0,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["project_id", "day"])
            )
            # The row lock makes this atomic across gateways, like a budget reservation.
            charged = await connection.execute(
                sa.update(days)
                .where(
                    days.c.project_id == item.project_id,
                    days.c.day == day,
                    days.c.spent_usd + amount_usd <= item.approval.daily_limit_usd,
                )
                .values(
                    spent_usd=days.c.spent_usd + amount_usd,
                    calls=days.c.calls + 1,
                    updated_at=now,
                )
            )
            return charged.rowcount == 1

    async def settle(
        self, item: LiveShadowItem, *, day: date, charged_usd: Decimal, cost_usd: Decimal | None
    ) -> None:
        """Replace the bound with the cost. ``None``: no call was made, so none is counted."""
        days = live_shadow_days
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.update(days)
                .where(days.c.project_id == item.project_id, days.c.day == day)
                .values(
                    spent_usd=days.c.spent_usd - charged_usd + (cost_usd or ZERO),
                    calls=days.c.calls - (1 if cost_usd is None else 0),
                    updated_at=datetime.now(UTC),
                )
            )

    async def record(self, record: LiveShadowRecord) -> None:
        served = record.served
        async with self._engine.begin() as connection:
            await connection.execute(
                sa.insert(live_shadow_results).values(
                    id=uuid4(),
                    org_id=record.org_id,
                    project_id=record.project_id,
                    config_id=record.config_id,
                    policy_version_id=record.policy_version_id,
                    request_id=record.request_id,
                    shadow_request_id=record.shadow_request_id,
                    task_class=record.task_class,
                    streamed=record.streamed,
                    outcome=record.outcome,
                    reason=record.reason[:40] if record.reason else None,
                    served_alias=served.alias,
                    served_deployment_id=served.deployment_id,
                    served_succeeded=served.succeeded,
                    served_latency_ms=served.latency_ms,
                    served_cost_usd=served.cost_usd,
                    served_cost_uncertain=served.cost_uncertain,
                    shadow_alias=record.shadow_alias,
                    shadow_deployment_id=record.shadow_deployment_id,
                    shadow_latency_ms=record.shadow_latency_ms,
                    shadow_cost_usd=record.shadow_cost_usd,
                    shadow_cost_uncertain=record.shadow_cost_uncertain,
                    answers_match=record.answers_match,
                    created_at=datetime.now(UTC),
                )
            )


@dataclass(slots=True)
class _Call:
    """How the shadow call itself went."""

    status: RequestStatus
    code: str | None = None
    answer: str | None = None


class LiveShadow:
    def __init__(
        self,
        *,
        store: LiveShadowStore,
        services: attempts.Services,
        ledger: Ledger,
        providers: Mapping[str, ProviderAdapter],
        allowed_hosts: frozenset[str],
        stream_max_seconds: float,
        state_timeout_seconds: float,
        metrics: GatewayMetrics,
        queue_size: int = QUEUE_SIZE,
    ) -> None:
        self._store = store
        self._services = services
        self._ledger = ledger
        self._providers = providers
        self._hosts = allowed_hosts
        self._stream_max = stream_max_seconds
        self._state_timeout = state_timeout_seconds
        self._metrics = metrics
        self._queue: asyncio.Queue[LiveShadowItem] = asyncio.Queue(maxsize=queue_size)
        self._workers: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self._workers = [
            asyncio.create_task(self._run(), name=f"live-shadow-{n}") for n in range(WORKERS)
        ]

    def submit(self, item: LiveShadowItem) -> bool:
        """Queue a sampled request. Never blocks and never raises; False means dropped."""
        try:
            if self._workers:
                self._queue.put_nowait(item)
                return True
        except asyncio.QueueFull:
            pass
        self._count("dropped")
        return False

    async def drain(self) -> None:
        await self._queue.join()

    async def aclose(self) -> None:
        """Stop now. What is queued is content nobody is waiting for, so it is dropped;
        a call in progress is cancelled and recorded as such."""
        workers, self._workers = self._workers, []
        for worker in workers:
            worker.cancel()
        for worker in workers:
            with contextlib.suppress(asyncio.CancelledError):
                await worker

    def _count(self, outcome: str) -> None:
        self._metrics.live_shadow.labels(outcome=outcome).inc()

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if time.monotonic() - item.queued_at > MAX_WAIT_SECONDS:
                    self._count("dropped")
                    continue
                record = await self._handle(item)
                if record is not None:
                    self._count(record.outcome)
                    async with asyncio.timeout(self._state_timeout):
                        await self._store.record(record)
            except Exception as exc:  # one sample must never take the worker down
                logger.warning(
                    "live shadow of request_id=%s failed (%s)", item.request_id, type(exc).__name__
                )
            finally:
                self._queue.task_done()

    async def _handle(self, item: LiveShadowItem) -> LiveShadowRecord | None:
        blank = LiveShadowRecord(
            org_id=item.org_id,
            project_id=item.project_id,
            config_id=item.approval.config_id,
            policy_version_id=item.shadow_policy.ref.version_id,
            request_id=item.request_id,
            task_class=item.features.task_class,
            streamed=item.chat.stream,
            outcome="skipped",
            served=replace(item.served, answer=None),
        )
        catalog = item.snapshot.catalog
        shadow = decide(RoutingService.inputs(item.snapshot, item.shadow_policy, item.features))
        alias = shadow.selected
        deployment = catalog.get(alias) if alias is not None else None
        if alias is None or deployment is None:
            return replace(blank, reason="NO_ELIGIBLE_DEPLOYMENT")
        if deployment.deployment_id == item.served.deployment_id:
            return None  # the same route: nothing to compare
        blank = replace(blank, shadow_alias=alias, shadow_deployment_id=deployment.deployment_id)

        as_named = replace(item.features, explicit_alias=alias)
        permitted = decide(RoutingService.inputs(item.snapshot, item.served_policy, as_named))
        if permitted.selected is None:
            return replace(blank, reason="NOT_PERMITTED")
        if host_of(deployment.base_url) not in self._hosts:
            return replace(blank, reason="HOST_NOT_ALLOWED")

        document = item.shadow_policy.document
        try:
            targets = attempts.targets_for(
                [alias], shadow, catalog, document, item.chat, self._providers
            )
        except GatewayError as error:
            return replace(blank, reason=error.code.value)
        bound = targets[0].reservation_usd
        if bound is None:
            return replace(blank, reason="PRICE_UNKNOWN")

        day = datetime.now(UTC).date()
        async with asyncio.timeout(self._state_timeout):
            charged = await self._store.charge(item, day=day, amount_usd=bound)
        if not charged:
            return replace(blank, reason="DAILY_LIMIT")

        start = RequestStart(
            id=uuid4(),
            request_id=new_request_id(),
            org_id=item.org_id,
            project_id=item.project_id,
            key_id=None,
            policy_version_id=item.shadow_policy.ref.version_id,
            requested_model="shadow/live",
            task_class=item.features.task_class,
            streamed=item.chat.stream,
            started_at=datetime.now(UTC),
            origin="shadow",
        )
        runner = attempts.AttemptRunner(
            self._services,
            request=start,
            chat=item.chat,
            targets=targets,
            # One attempt: a retry would hide the failure this is here to count.
            policy=replace(
                attempts.RetryPolicy.of(document, backoff_seconds=0),
                max_attempts=1,
                transient_statuses=frozenset(),
            ),
        )
        try:
            async with asyncio.timeout(self._state_timeout):
                await self._ledger.begin(start)
        except Exception:
            await self._settle(item, day, bound, None)  # nothing was sent
            raise
        # Cancelled from here on (shutdown), the day keeps the bound: the cost is unknown.
        call = await self._call(start, runner, item.chat)

        totals = runner.totals
        made = totals.dispatched > 0
        await self._settle(item, day, bound, totals.cost_usd if made else None)
        record = replace(blank, shadow_request_id=start.request_id)
        if not made:
            reason = totals.skipped[-1][0].value if totals.skipped else call.code
            return replace(record, reason=reason)
        succeeded = call.status is RequestStatus.SUCCEEDED
        first_byte = totals.upstream_first_byte_seconds
        return replace(
            record,
            outcome="succeeded" if succeeded else "failed",
            reason=call.code,
            shadow_latency_ms=None if first_byte is None else int(first_byte * 1000),
            shadow_cost_usd=totals.cost_usd,
            shadow_cost_uncertain=totals.cost_uncertain,
            answers_match=None
            if not succeeded or item.served.answer is None or call.answer is None
            else item.served.answer.strip() == call.answer.strip(),
        )

    async def _settle(
        self, item: LiveShadowItem, day: date, charged: Decimal, cost: Decimal | None
    ) -> None:
        """A failure leaves the upper bound charged: too much rather than too little."""
        try:
            async with asyncio.timeout(self._state_timeout):
                await self._store.settle(item, day=day, charged_usd=charged, cost_usd=cost)
        except Exception as exc:
            logger.warning("settling a live shadow call failed (%s)", type(exc).__name__)

    async def _call(
        self, start: RequestStart, runner: attempts.AttemptRunner, chat: ChatRequest
    ) -> _Call:
        call = _Call(RequestStatus.CANCELLED)
        try:
            if not chat.stream:
                _, response = await runner.complete()
                call = _Call(RequestStatus.SUCCEEDED, answer=collect.message_text(response.payload))
            else:
                opened = await runner.open_stream()
                outcome = stream.StreamOutcome(client_disconnected=True)
                try:
                    outcome, _ = await collect.drain(opened, max_seconds=self._stream_max)
                finally:
                    with anyio.CancelScope(shield=True):
                        await runner.finish_stream(opened, outcome)
                call = (
                    _Call(RequestStatus.SUCCEEDED)
                    if outcome.completed
                    else _Call(RequestStatus.INTERRUPTED, code="STREAM_INTERRUPTED")
                )
        except GatewayError as error:
            refused = runner.totals.dispatched == 0
            call = _Call(
                RequestStatus.REJECTED if refused else RequestStatus.FAILED, code=error.code.value
            )
        finally:
            await self._finish(start, runner, call)
        return call

    async def _finish(
        self, start: RequestStart, runner: attempts.AttemptRunner, call: _Call
    ) -> None:
        if runner.database_timed_out:
            return  # as for any request (ADR 0044): the record stays in progress
        totals, now = runner.totals, datetime.now(UTC)
        served = totals.served
        end = RequestEnd(
            status=call.status,
            ended_at=now,
            duration_ms=max(0, int((now - start.started_at).total_seconds() * 1000)),
            attempt_count=totals.dispatched,
            error_code=call.code,
            served_alias=served.alias if served else None,
            served_deployment_id=served.deployment.deployment_id if served else None,
            cost_usd=totals.cost_usd if totals.dispatched else None,
            cost_uncertain=totals.cost_uncertain,
        )
        try:
            with anyio.CancelScope(shield=True):
                async with asyncio.timeout(self._state_timeout):
                    await self._ledger.finish(start, end)
        except Exception as exc:
            logger.error(
                "request_id=%s could not be closed in the ledger (%s)",
                start.request_id,
                type(exc).__name__,
            )
