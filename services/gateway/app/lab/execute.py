"""One live Lab call along the aliases a stored decision chose (ADR 0030).

The control plane decides from a stored snapshot; the call itself happens now, so
the gateway checks it again against the project's live state before anything is
sent, and never loosens a hard constraint to make the call happen:

1. Each named alias must still resolve to the deployment the decision chose
   (``CATALOG_CHANGED`` otherwise), and that deployment's host must be on the
   operator's Lab list (``LIVE_HOST_NOT_ALLOWED``).
2. The policy is applied to the live state: an alias that is not eligible now (an
   open circuit, the budget, a gate) is not called. None eligible: ``NOT_ELIGIBLE``
   with each alias's reason codes.
3. The call goes through ``AttemptRunner``, like an application's: deployment
   admission, circuit breakers, budget reservations, retries and fallback within
   the policy, metering. The ledger row has ``origin = 'lab'``, no key and the
   policy version only when the policy is a published version.

The answer includes the completion's text, because the caller scores it (an
evaluation run) or shows it (the playground). The gateway keeps none of it and
never logs it.
"""

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import anyio
from adaptive_router import PolicyConfigurationError, PolicyDocument, decide

from app.errors import ErrorCode, GatewayError
from app.execution import attempts, stream
from app.lab.capture import host_of, snapshot_document
from app.metering.ledger import Ledger, RequestEnd, RequestStart, RequestStatus
from app.providers.base import ChatRequest, ProviderAdapter, ProviderError, Usage, UsageSource
from app.routing.service import RoutingService, routing_request, unavailable

logger = logging.getLogger("tenax.gateway.lab")

PURPOSES = ("benchmark", "evaluation", "playground")

# Refusals before any upstream call: nothing was sent, nothing was spent.
_REJECTIONS = frozenset(
    {
        ErrorCode.NO_ELIGIBLE_DEPLOYMENT,
        ErrorCode.BUDGET_EXCEEDED,
        ErrorCode.UNSUPPORTED_FEATURE,
    }
)


@dataclass(frozen=True, slots=True)
class LabCall:
    org_id: UUID
    project_id: UUID
    purpose: str
    task_class: str
    document: PolicyDocument
    # Set only when ``document`` is exactly a published version of the project.
    policy_version_id: UUID | None
    # (alias, the deployment the stored decision expects behind it), in order.
    targets: tuple[tuple[str, UUID], ...]
    chat: ChatRequest
    request_id: str


@dataclass(slots=True)
class LabOutcome:
    # succeeded | failed (an upstream or gateway error) | refused (nothing was sent)
    status: str
    code: str | None = None
    reasons: dict[str, list[str]] = field(default_factory=dict)
    # The ledger row's req_... id: what Insights shows the call's trace under.
    request_id: str | None = None
    served_alias: str | None = None
    served_deployment_id: UUID | None = None
    attempts: int = 0
    cost_usd: Decimal | None = None
    cost_uncertain: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_source: str | None = None
    ttfb_ms: int | None = None
    duration_ms: int = 0
    content: str | None = None


def _refused(code: str, reasons: Mapping[str, Sequence[str]] | None = None) -> LabOutcome:
    return LabOutcome(
        status="refused",
        code=code,
        reasons={alias: list(codes) for alias, codes in (reasons or {}).items()},
    )


def _message_text(payload: Mapping[str, Any]) -> str | None:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else None


def _delta_text(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    delta = choices[0].get("delta")
    content = delta.get("content") if isinstance(delta, dict) else None
    return content if isinstance(content, str) else ""


class _TooLong(Exception):
    pass


async def _drain(
    opened: attempts.InFlightStream, *, max_seconds: float
) -> tuple[stream.StreamOutcome, str]:
    """Read a stream to its end, keeping its text and usage (never written anywhere)."""
    outcome = stream.StreamOutcome()
    parts: list[str] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    pending: Any = opened.first
    try:
        while True:
            if pending is None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise _TooLong
                try:
                    async with asyncio.timeout(remaining):
                        pending = await anext(opened.events)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise _TooLong from exc
            chunk, pending = pending, None
            outcome.chunks += 1
            if chunk.usage is not None:
                outcome.usage = chunk.usage
            parts.append(_delta_text(chunk.payload))
        outcome.completed = True
    except ProviderError as exc:
        outcome.failure = exc.detail
    except _TooLong:
        outcome.failure = stream.TOO_LONG_FAILURE
    finally:
        with anyio.CancelScope(shield=True):
            aclose = getattr(opened.events, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # cleanup must never mask the outcome
                    logger.warning("closing a lab stream failed", exc_info=True)
    return outcome, "".join(parts)


class LabExecutor:
    def __init__(
        self,
        *,
        routing: RoutingService,
        services: attempts.Services,
        ledger: Ledger,
        providers: Mapping[str, ProviderAdapter],
        lab_hosts: frozenset[str],
        backoff_seconds: float,
        stream_max_seconds: float,
        state_timeout_seconds: float,
    ) -> None:
        self._routing = routing
        self._services = services
        self._ledger = ledger
        self._providers = providers
        self._lab_hosts = lab_hosts
        self._backoff = backoff_seconds
        self._stream_max = stream_max_seconds
        self._state_timeout = state_timeout_seconds

    async def run(self, call: LabCall) -> LabOutcome:
        started = time.monotonic()
        state = await self._routing.lab_state(call.org_id, call.project_id, [call.task_class])
        if state is None:
            return _refused("PROJECT_NOT_FOUND")
        catalog = state.catalog
        aliases: list[str] = []
        for alias, deployment_id in call.targets:
            deployment = catalog.get(alias)
            if deployment is None or deployment.deployment_id != deployment_id:
                return _refused("CATALOG_CHANGED")
            if host_of(deployment.base_url) not in self._lab_hosts:
                return _refused("LIVE_HOST_NOT_ALLOWED")
            aliases.append(alias)

        open_aliases = await self._routing.open_aliases(catalog)
        live = snapshot_document(state, open_aliases=open_aliases, captured_at=datetime.now(UTC))
        features = routing_request(call.chat, task_class=call.task_class, explicit_alias=None)
        try:
            decision = decide(live.inputs(features, call.document))
        except PolicyConfigurationError:
            return _refused("POLICY_INVALID")
        eligible: list[str] = []
        reasons: dict[str, list[str]] = {}
        for alias in aliases:
            evaluation = decision.candidate(alias)
            if evaluation is not None and evaluation.eligible:
                eligible.append(alias)
            else:
                reasons[alias] = list(evaluation.reasons) if evaluation else ["NOT_IN_CATALOG"]
        if not eligible:
            return _refused("NOT_ELIGIBLE", reasons)
        if not call.document.reliability.fallback_before_first_byte:
            eligible = eligible[:1]
        try:
            targets = attempts.targets_for(
                eligible, decision, catalog, call.document, call.chat, self._providers
            )
        except GatewayError as error:
            return _refused(error.code.value)

        start = RequestStart(
            id=uuid4(),
            request_id=call.request_id,
            org_id=call.org_id,
            project_id=call.project_id,
            key_id=None,
            policy_version_id=call.policy_version_id,
            requested_model=f"lab/{call.purpose}",
            task_class=call.task_class,
            streamed=call.chat.stream,
            started_at=datetime.now(UTC),
            origin="lab",
        )
        # Latency is measured from here, as the ledger measures it: the call, not the
        # lookup of the project's state that preceded it.
        call_started = time.monotonic()
        try:
            async with asyncio.timeout(self._state_timeout):
                await self._ledger.begin(start)
        except Exception as exc:
            logger.error("lab request record unavailable (%s)", type(exc).__name__)
            raise unavailable("Metering is temporarily unavailable.") from exc

        runner = attempts.AttemptRunner(
            self._services,
            request=start,
            chat=call.chat,
            targets=targets,
            policy=attempts.RetryPolicy.of(call.document, backoff_seconds=self._backoff),
        )
        content: str | None = None
        usage: Usage | None = None
        ttfb_ms: int | None = None
        status = RequestStatus.SUCCEEDED
        failure: str | None = None
        try:
            if not call.chat.stream:
                _, result = await runner.complete()
                content = _message_text(result.payload)
                usage = result.usage
            else:
                opened = await runner.open_stream()
                ttfb_ms = int((time.monotonic() - call_started) * 1000)
                try:
                    outcome, content = await _drain(opened, max_seconds=self._stream_max)
                except BaseException:
                    with anyio.CancelScope(shield=True):
                        await runner.finish_stream(
                            opened, stream.StreamOutcome(client_disconnected=True)
                        )
                    raise
                await runner.finish_stream(opened, outcome)
                usage = outcome.usage
                if not outcome.completed:
                    status = RequestStatus.INTERRUPTED
                    failure = ErrorCode.STREAM_INTERRUPTED.value
        except GatewayError as error:
            totals = runner.totals
            rejected = error.code in _REJECTIONS and totals.dispatched == 0
            await self._finish(
                start,
                RequestStatus.REJECTED if rejected else RequestStatus.FAILED,
                runner,
                error_code=error.code.value,
            )
            self._log(call, "failed", error.code.value, totals.dispatched, started)
            return self._outcome(
                "failed", error.code.value, start, totals, None, None, None, call_started
            )
        except BaseException:
            await self._finish(start, RequestStatus.CANCELLED, runner, error_code=None)
            raise

        totals = runner.totals
        await self._finish(start, status, runner, error_code=failure)
        label = "succeeded" if status is RequestStatus.SUCCEEDED else "failed"
        self._log(call, label, failure, totals.dispatched, started)
        return self._outcome(label, failure, start, totals, usage, content, ttfb_ms, call_started)

    def _outcome(
        self,
        label: str,
        code: str | None,
        start: RequestStart,
        totals: attempts.Totals,
        usage: Usage | None,
        content: str | None,
        ttfb_ms: int | None,
        started: float,
    ) -> LabOutcome:
        served = totals.served
        reported = usage is not None and usage.source is UsageSource.REPORTED
        return LabOutcome(
            status=label,
            code=code,
            request_id=start.request_id,
            served_alias=served.alias if served else None,
            served_deployment_id=served.deployment.deployment_id if served else None,
            attempts=totals.dispatched,
            cost_usd=totals.cost_usd if totals.dispatched else None,
            cost_uncertain=totals.cost_uncertain,
            input_tokens=usage.prompt_tokens if usage is not None and reported else None,
            output_tokens=usage.completion_tokens if usage is not None and reported else None,
            usage_source=usage.source.value if usage is not None else None,
            ttfb_ms=ttfb_ms,
            duration_ms=int((time.monotonic() - started) * 1000),
            content=content,
        )

    async def _finish(
        self,
        start: RequestStart,
        status: RequestStatus,
        runner: attempts.AttemptRunner,
        *,
        error_code: str | None,
    ) -> None:
        if runner.database_timed_out:
            # The database is not answering; a call waits out one timeout (ADR 0044).
            logger.error(
                "lab request %s was not closed in the ledger: the database did not answer",
                start.request_id,
            )
            return
        totals = runner.totals
        now = datetime.now(UTC)
        served = totals.served
        end = RequestEnd(
            status=status,
            ended_at=now,
            duration_ms=max(0, int((now - start.started_at).total_seconds() * 1000)),
            attempt_count=totals.dispatched,
            error_code=error_code,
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
                "lab request %s could not be closed in the ledger (%s)",
                start.request_id,
                type(exc).__name__,
            )

    @staticmethod
    def _log(
        call: LabCall, outcome: str, code: str | None, dispatched: int, started: float
    ) -> None:
        """Metadata only, never content."""
        logger.info(
            "lab request_id=%s project_id=%s purpose=%s task_class=%s outcome=%s code=%s "
            "attempts=%d duration_ms=%d",
            call.request_id,
            call.project_id,
            call.purpose,
            call.task_class,
            outcome,
            code or "-",
            dispatched,
            round((time.monotonic() - started) * 1000),
        )
