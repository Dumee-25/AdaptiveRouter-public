"""Bounded retries and pre-stream fallback (SPEC.md sections 8.1 to 8.3).

One request may make several *attempts*. The plan is the router's choice
followed, when the policy allows fallback, by the decision's ranked backups:
every one of them already passed every hard constraint of the same immutable
policy version, so falling back never relaxes a constraint (SPEC.md section 8.2).

The rules:

- At most ``reliability.max_total_attempts`` upstream calls, all inside the
  policy's overall deadline (``constraints.deadline_ms``). For a stream the
  deadline covers the time to the first chunk; after that the stream has its own cap.
- Only a *transient* failure leads to another attempt: a timeout or a connection
  failure before the response started, or an upstream status in the policy's
  ``retry_transient_statuses``. Anything else (a 400, a rejected credential, a
  malformed response) is final: there is no blind fallback.
- The next distinct target is tried first. Only when none is left is the last
  deployment retried, after its ``Retry-After`` or a short backoff, and only if
  that wait fits in the remaining deadline. A ``Retry-After`` beyond the deadline
  means no retry (SPEC.md section 8.4).
- Each attempt is admitted separately: its deployment's circuit breaker,
  concurrency ceiling and provider rate cap (Redis), and its cost upper bound
  reserved against the project's budgets (PostgreSQL). A target that is refused is
  *skipped* (recorded, not counted as an attempt) and the next one is considered.
- A stream commits to the attempt that produced its first chunk. Nothing after
  that ever moves to another model (ADR 0012): the stream relay ends it instead.

Every attempt, skipped or made, is written to the ledger with its usage and cost. The
one that ends the request (it was served, or its stream ended) is written with the
request's outcome, in one write: ``close_request`` (ADR 0045).
A request waits out at most one database timeout: once one of its database calls has
timed out, its later records are not attempted and a reservation it still needs is
refused at once (ADR 0044).
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

import anyio
from adaptive_router import Decision, PolicyDocument, RateCard, cost_usd
from tenax_security.vault import CredentialOpener

from app.catalog import Catalog, Governance
from app.coordination.state import (
    CoordinationUnavailable,
    Coordinator,
    DeploymentAdmission,
    DeploymentVerdict,
    Outcome,
)
from app.errors import ErrorCode, GatewayError
from app.execution import dispatcher, stream
from app.metering.ledger import (
    AttemptRecord,
    CostRecord,
    LastAttempt,
    Ledger,
    RequestEnd,
    RequestStart,
    Reservation,
    ReservationStatus,
    UsageRecord,
    reservation_expiry,
)
from app.metrics import (
    CIRCUIT_CLOSED,
    CIRCUIT_HALF_OPEN,
    CIRCUIT_OPEN,
    GatewayMetrics,
    code_label,
    provider_label,
)
from app.providers.base import (
    ChatRequest,
    Deployment,
    ProviderAdapter,
    ProviderError,
    ProviderErrorKind,
    ProviderResponse,
    StreamChunk,
    UnsupportedFeatureError,
    Usage,
    UsageSource,
)
from app.providers.credentials import CredentialUnusable, open_credential
from app.routing.service import unavailable, with_policy_timeouts

logger = logging.getLogger("tenax.gateway.attempts")

# Below this much time left there is no point starting an attempt.
MIN_ATTEMPT_SECONDS = 0.05
MAX_BACKOFF_SECONDS = 2.0
# Releasing a deployment's slot after a call (Redis) may take this long.
CLEANUP_SECONDS = 5.0

_FAILURE_KINDS = frozenset(
    {
        ProviderErrorKind.TIMEOUT,
        ProviderErrorKind.UNAVAILABLE,
        ProviderErrorKind.INVALID_RESPONSE,
        ProviderErrorKind.INTERRUPTED,
    }
)


class AttemptKind(StrEnum):
    INITIAL = "initial"  # the routed choice
    RETRY = "retry"  # the same deployment again
    FALLBACK = "fallback"  # another eligible alias from the decision's ranking


class SkipReason(StrEnum):
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    CIRCUIT_PROBING = "CIRCUIT_PROBING"
    CONCURRENCY_FULL = "CONCURRENCY_FULL"
    RATE_CAP = "RATE_CAP"
    BUDGET_INSUFFICIENT = "BUDGET_INSUFFICIENT"
    REQUEST_COST_CAP = "REQUEST_COST_CAP"


# Which refusals count as spend and which as rate or concurrency (metrics only).
_BUDGET_SCOPE = {
    "BUDGET_INSUFFICIENT": "project",
    "REQUEST_COST_CAP": "request",
}
_LIMIT_SKIPS = frozenset({"RATE_CAP", "CONCURRENCY_FULL"})
_CIRCUIT_GAUGE = {
    DeploymentVerdict.CIRCUIT_OPEN: CIRCUIT_OPEN,
    DeploymentVerdict.CIRCUIT_PROBING: CIRCUIT_HALF_OPEN,
}

_SKIP_FOR_VERDICT = {
    DeploymentVerdict.CIRCUIT_OPEN: SkipReason.CIRCUIT_OPEN,
    DeploymentVerdict.CIRCUIT_PROBING: SkipReason.CIRCUIT_PROBING,
    DeploymentVerdict.CONCURRENCY_FULL: SkipReason.CONCURRENCY_FULL,
    DeploymentVerdict.RATE_CAP: SkipReason.RATE_CAP,
}


@dataclass(frozen=True, slots=True)
class Target:
    """One eligible alias the request may be sent to, with what admission needs."""

    alias: str
    provider: str  # the vendor label, for records
    deployment: Deployment  # policy timeouts applied; credential still sealed
    adapter: ProviderAdapter
    governance: Governance
    rate: RateCard | None
    input_tokens: int
    reservation_output_tokens: int
    reservation_usd: Decimal | None


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int
    transient_statuses: frozenset[int]
    deadline_seconds: float
    request_cost_cap_usd: Decimal | None
    backoff_seconds: float

    @classmethod
    def of(cls, document: PolicyDocument, *, backoff_seconds: float) -> "RetryPolicy":
        return cls(
            max_attempts=document.reliability.max_total_attempts,
            transient_statuses=frozenset(document.reliability.retry_transient_statuses),
            deadline_seconds=document.constraints.deadline_ms / 1000,
            request_cost_cap_usd=document.constraints.max_estimated_request_cost_usd,
            backoff_seconds=backoff_seconds,
        )


def plan_targets(
    decision: Decision,
    catalog: Catalog,
    document: PolicyDocument,
    chat: ChatRequest,
    providers: Mapping[str, ProviderAdapter],
    *,
    explicit: bool,
) -> list[Target]:
    """The selected alias, then (if the policy allows fallback) its ranked backups.

    A caller who named an alias gets that alias only: falling back to another
    model would override their choice. A backup whose adapter cannot map the
    request faithfully is left out (SPEC.md section 8.2: cross-provider fallback
    requires successful semantic mapping); if the *selected* one cannot, the
    request is refused as unsupported, as before.
    """
    if decision.selected is None:
        return []
    aliases = [decision.selected]
    if not explicit and document.reliability.fallback_before_first_byte:
        aliases += [alias for alias in decision.ranking if alias != decision.selected]
    return targets_for(aliases, decision, catalog, document, chat, providers)


def targets_for(
    aliases: Sequence[str],
    decision: Decision,
    catalog: Catalog,
    document: PolicyDocument,
    chat: ChatRequest,
    providers: Mapping[str, ProviderAdapter],
) -> list[Target]:
    """Targets for these aliases, in order, priced from ``decision``'s evaluations.

    The first alias is the one the request is for: if it cannot be called or cannot
    map the request, that is the request's error. A later one is left out instead.
    Tenax Lab passes the aliases a stored decision chose (ADR 0030).
    """
    targets: list[Target] = []
    first = aliases[0] if aliases else None
    for alias in aliases:
        configured = catalog.get(alias)
        evaluation = decision.candidate(alias)
        adapter = providers.get(configured.provider_type) if configured else None
        if configured is None or evaluation is None or adapter is None:
            if alias == first:
                raise GatewayError(
                    ErrorCode.INTERNAL_ERROR, "The selected deployment is not available."
                )
            continue
        deployment = with_policy_timeouts(configured, document)
        reservation_tokens = (
            evaluation.reservation_output_tokens.tokens
            if evaluation.reservation_output_tokens is not None
            else 0
        )
        try:
            adapter.validate_capabilities(
                replace(chat, output_token_bound=reservation_tokens or None), deployment
            )
        except UnsupportedFeatureError as exc:
            if alias == first:
                raise GatewayError(
                    ErrorCode.UNSUPPORTED_FEATURE,
                    f"The model alias {alias!r} does not support {exc.feature}.",
                ) from exc
            logger.info("backup %s left out: its adapter cannot map the request", alias)
            continue
        candidate = catalog.candidates.get(alias)
        targets.append(
            Target(
                alias=alias,
                provider=candidate.provider if candidate else configured.provider_type,
                deployment=deployment,
                adapter=adapter,
                governance=catalog.governance_of(alias),
                rate=candidate.rate_card if candidate else None,
                input_tokens=decision.input_tokens.tokens,
                reservation_output_tokens=reservation_tokens,
                reservation_usd=evaluation.reservation_cost_usd,
            )
        )
    return targets


def with_credential(opener: CredentialOpener, deployment: Deployment) -> Deployment:
    """The deployment with its credential opened, for this call only.

    Opened at the moment of use and never cached on the catalog or logged. A
    credential that cannot be opened (a key was rotated out, or the row was
    tampered with) is a configuration fault, not the caller's, and is reported
    without any detail.
    """
    if deployment.sealed_credential is None:
        return deployment
    if deployment.org_id is None or deployment.provider_account_id is None:
        raise GatewayError(ErrorCode.INTERNAL_ERROR, "The provider credential could not be used.")
    try:
        secret = open_credential(
            opener,
            org_id=deployment.org_id,
            provider_account_id=deployment.provider_account_id,
            sealed=deployment.sealed_credential,
        )
    except CredentialUnusable:
        raise GatewayError(
            ErrorCode.INTERNAL_ERROR, "The provider credential could not be used."
        ) from None
    return replace(deployment, api_key=secret)


def _bounded(deployment: Deployment, remaining: float) -> Deployment:
    """The deployment's timeouts, cut to what is left of the request's deadline."""
    deadline = min(deployment.request_deadline_seconds, remaining)
    first_byte = min(deployment.first_byte_timeout_seconds, deadline)
    connect = min(deployment.connect_timeout_seconds, first_byte)
    return replace(
        deployment,
        connect_timeout_seconds=connect,
        first_byte_timeout_seconds=first_byte,
        request_deadline_seconds=deadline,
    )


@dataclass(frozen=True, slots=True)
class Services:
    """What the runner works with. One instance per application."""

    coordinator: Coordinator
    ledger: Ledger
    opener: CredentialOpener
    default_max_concurrency: int
    lease_ttl_seconds: float
    state_timeout_seconds: float
    metrics: GatewayMetrics | None = None


@dataclass(slots=True)
class _Held:
    """What one attempt holds while it runs, so it can always be given back."""

    target: Target
    ordinal: int
    kind: AttemptKind
    started_at: datetime
    started: float
    admission: DeploymentAdmission | None = None
    reservation: Reservation | None = None
    first_byte_ms: int | None = None
    # When the upstream call itself began (after admission and the budget), and how
    # long the upstream took to answer: the part of the request that is not the gateway.
    dispatched_at: float | None = None
    upstream_first_byte_seconds: float | None = None


@dataclass(slots=True)
class InFlightStream:
    """A stream whose first chunk has arrived: committed to this attempt."""

    target: Target
    first: StreamChunk
    events: AsyncIterator[StreamChunk]
    held: _Held


@dataclass(slots=True)
class Totals:
    """What the request's attempts added up to."""

    dispatched: int = 0
    cost_usd: Decimal = Decimal(0)
    cost_uncertain: bool = False
    tokens: int = 0
    skipped: list[tuple[SkipReason, int]] = field(default_factory=list)
    served: Target | None = None
    # The served attempt's time from dispatch to its response or first chunk.
    upstream_first_byte_seconds: float | None = None


class AttemptRunner:
    def __init__(
        self,
        services: Services,
        *,
        request: RequestStart,
        chat: ChatRequest,
        targets: Sequence[Target],
        policy: RetryPolicy,
        budgeted: bool = True,
    ) -> None:
        """``budgeted`` is False when the routing snapshot found no budget in the project:
        the first attempt then has nothing to reserve against."""
        self._services = services
        self._request = request
        self._chat = chat
        self._targets = list(targets)
        self._policy = policy
        self._budgeted = budgeted
        self._ordinal = 0
        self._deadline = time.monotonic() + policy.deadline_seconds
        self._metrics = services.metrics
        # What made the previous target fail or be skipped (for the fallback metric).
        self._last_reason: str | None = None
        self.totals = Totals()
        # Set when one of this request's database calls timed out: the database is not
        # answering, and nothing more in this request waits for it (ADR 0044).
        self.database_timed_out = False
        # The attempt that ended the request, still to be recorded: ``close_request``
        # writes it with the request's outcome.
        self.last_attempt: LastAttempt | None = None

    # --- public -----------------------------------------------------------------

    async def complete(self) -> tuple[Target, ProviderResponse]:
        result = await self._run("complete")
        if not isinstance(result, tuple):  # pragma: no cover - by construction
            raise GatewayError(ErrorCode.INTERNAL_ERROR, "Internal gateway error.")
        return result

    async def open_stream(self) -> InFlightStream:
        result = await self._run("stream")
        if not isinstance(result, InFlightStream):  # pragma: no cover - by construction
            raise GatewayError(ErrorCode.INTERNAL_ERROR, "Internal gateway error.")
        return result

    async def finish_stream(self, opened: InFlightStream, outcome: stream.StreamOutcome) -> str:
        """Close the committed attempt once the relay has ended. Returns its outcome."""
        if outcome.completed:
            label = "succeeded"
            health = Outcome.SUCCESS
        elif outcome.client_disconnected:
            label = "cancelled"
            health = Outcome.NEUTRAL
        elif outcome.failure == stream.TOO_LONG_FAILURE:
            label = "interrupted"
            health = Outcome.NEUTRAL  # the gateway's cap, not the upstream's fault
        else:
            label = "interrupted"
            health = Outcome.FAILURE
        await self._close(
            opened.held,
            outcome=label,
            health=health,
            usage=outcome.usage,
            may_have_used_tokens=True,
            error_type=None if outcome.completed else (outcome.failure or label)[:40],
            last=True,
        )
        return label

    # --- the loop ---------------------------------------------------------------

    async def _run(
        self, mode: Literal["complete", "stream"]
    ) -> tuple[Target, ProviderResponse] | InFlightStream:
        last_error: ProviderError | None = None
        last_target: Target | None = None
        retries = 0
        index = 0
        while self.totals.dispatched < self._policy.max_attempts:
            wait = 0.0
            if index < len(self._targets):
                target = self._targets[index]
                index += 1
            elif last_error is not None and last_target is not None:
                retry_wait = self._retry_wait(last_error, retries)
                if retry_wait is None:
                    break
                target, wait = last_target, retry_wait
                retries += 1
            else:
                break

            if wait > 0:
                await asyncio.sleep(wait)
            remaining = self._deadline - time.monotonic()
            if remaining <= MIN_ATTEMPT_SECONDS:
                break

            kind = self._kind(target, last_target)
            if kind is AttemptKind.FALLBACK and self._metrics is not None:
                self._metrics.fallbacks.labels(reason=code_label(self._last_reason)).inc()
            outcome = await self._attempt(target, kind, remaining, mode)
            if isinstance(outcome, SkipReason):
                self._last_reason = outcome.value
                if kind is AttemptKind.RETRY:
                    break  # the deployment cannot take a retry now; nothing else is left
                continue
            if isinstance(outcome, ProviderError):
                self._last_reason = str(outcome.kind)
                last_error, last_target = outcome, target
                if not self._transient(outcome):
                    break
                continue
            return outcome
        raise self._final_error(last_error)

    def _kind(self, target: Target, previous: Target | None) -> AttemptKind:
        if previous is not None and previous.deployment.deployment_id == (
            target.deployment.deployment_id
        ):
            return AttemptKind.RETRY
        if self._targets and target is self._targets[0]:
            return AttemptKind.INITIAL
        return AttemptKind.FALLBACK

    def _transient(self, error: ProviderError) -> bool:
        if not error.retryable:
            return False
        if error.upstream_status is None:  # no response: connect failure or timeout
            return True
        return error.upstream_status in self._policy.transient_statuses

    def _retry_wait(self, error: ProviderError, retries: int) -> float | None:
        """How long to wait before retrying the same deployment, or None for no retry."""
        if not self._transient(error):
            return None
        remaining = self._deadline - time.monotonic()
        if error.retry_after_seconds is not None:
            wait = error.retry_after_seconds
        else:
            wait = min(self._policy.backoff_seconds * (2**retries), MAX_BACKOFF_SECONDS)
        if wait + MIN_ATTEMPT_SECONDS >= remaining:
            return None  # Retry-After beyond the deadline: skip the retry (SPEC.md 8.4)
        return wait

    def _final_error(self, last_error: ProviderError | None) -> GatewayError:
        if last_error is not None:
            return dispatcher.to_gateway_error(last_error)
        reasons = {reason for reason, _ in self.totals.skipped}
        if reasons & {SkipReason.BUDGET_INSUFFICIENT, SkipReason.REQUEST_COST_CAP}:
            return GatewayError(
                ErrorCode.BUDGET_EXCEEDED,
                "The project's budget has not enough left for this request.",
            )
        if reasons:
            wait = min(seconds for _, seconds in self.totals.skipped)
            return GatewayError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "The upstream is unavailable.",
                headers={"Retry-After": str(max(1, wait))},
            )
        return GatewayError(ErrorCode.UPSTREAM_TIMEOUT, "The upstream did not respond in time.")

    # --- one attempt ------------------------------------------------------------

    async def _attempt(
        self,
        target: Target,
        kind: AttemptKind,
        remaining: float,
        mode: Literal["complete", "stream"],
    ) -> tuple[Target, ProviderResponse] | InFlightStream | ProviderError | SkipReason:
        self._ordinal += 1
        held = _Held(
            target=target,
            ordinal=self._ordinal,
            kind=kind,
            started_at=datetime.now(UTC),
            started=time.monotonic(),
        )
        try:
            skip = await self._admit(held)
            if skip is not None:
                return skip
            deployment = with_credential(
                self._services.opener, _bounded(target.deployment, remaining)
            )
            chat = replace(self._chat, output_token_bound=target.reservation_output_tokens or None)
            prepared = target.adapter.prepare_request(chat, deployment)
            self.totals.dispatched += 1
            held.dispatched_at = time.monotonic()
            if mode == "complete":
                response = await dispatcher.complete(target.adapter, deployment, prepared)
            else:
                first, events = await stream.open_stream(target.adapter, deployment, prepared)
        except ProviderError as error:
            with anyio.CancelScope(shield=True):
                await self._close(
                    held,
                    outcome="failed",
                    health=Outcome.FAILURE if error.kind in _FAILURE_KINDS else Outcome.NEUTRAL,
                    usage=None,
                    may_have_used_tokens=error.may_have_used_tokens,
                    error_type=str(error.kind),
                    response_status=error.upstream_status,
                )
            logger.info(
                "request_id=%s attempt=%d alias=%s kind=%s failed: %s",
                self._request.request_id,
                held.ordinal,
                target.alias,
                kind,
                error.detail,
            )
            return error
        except GatewayError:
            # The credential could not be opened, or admission state was lost.
            with anyio.CancelScope(shield=True):
                await self._close(
                    held,
                    outcome="failed",
                    health=Outcome.NEUTRAL,
                    usage=None,
                    may_have_used_tokens=False,
                    error_type="gateway_error",
                    dispatched=held.admission is not None,
                )
            raise
        except BaseException:
            # Cancelled (the client went away, or shutdown). Give everything back.
            with anyio.CancelScope(shield=True):
                await self._close(
                    held,
                    outcome="cancelled",
                    health=Outcome.NEUTRAL,
                    usage=None,
                    may_have_used_tokens=True,
                    error_type="cancelled",
                    dispatched=held.admission is not None,
                )
            raise

        answered = time.monotonic()
        held.first_byte_ms = int((answered - held.started) * 1000)
        if held.dispatched_at is not None:
            held.upstream_first_byte_seconds = answered - held.dispatched_at
        self.totals.served = target
        self.totals.upstream_first_byte_seconds = held.upstream_first_byte_seconds
        if mode == "complete":
            with anyio.CancelScope(shield=True):
                await self._close(
                    held,
                    outcome="succeeded",
                    health=Outcome.SUCCESS,
                    usage=response.usage,
                    may_have_used_tokens=True,
                    error_type=None,
                    response_status=response.upstream_status,
                    last=True,
                )
            return target, response
        return InFlightStream(target=target, first=first, events=events, held=held)

    async def _admit(self, held: _Held) -> SkipReason | None:
        """The deployment's capacity and health, then the budget. None when admitted."""
        target = held.target
        cap = self._policy.request_cost_cap_usd
        if (
            cap is not None
            and target.reservation_usd is not None
            and self.totals.cost_usd + target.reservation_usd > cap
        ):
            return await self._skip(held, SkipReason.REQUEST_COST_CAP, 1)

        deployment_id = target.deployment.deployment_id
        if deployment_id is not None:
            try:
                async with asyncio.timeout(self._services.state_timeout_seconds):
                    admission = await self._services.coordinator.admit_deployment(
                        deployment_id,
                        max_concurrency=target.governance.max_concurrency
                        or self._services.default_max_concurrency,
                        rate_limit_rpm=target.governance.rate_limit_rpm,
                    )
            except (CoordinationUnavailable, TimeoutError) as exc:
                logger.error("admission state unavailable (%s)", type(exc).__name__)
                raise unavailable("Admission control is temporarily unavailable.") from exc
            self._observe_circuit(deployment_id, admission.verdict)
            if admission.verdict is not DeploymentVerdict.ALLOWED:
                return await self._skip(
                    held, _SKIP_FOR_VERDICT[admission.verdict], admission.retry_after_seconds
                )
            held.admission = admission

        # The snapshot was read moments before the first attempt. A later one looks again:
        # a budget may have been set while the earlier attempts ran.
        if target.reservation_usd is not None and (self._budgeted or held.ordinal > 1):
            try:
                if self.database_timed_out:
                    raise TimeoutError
                async with asyncio.timeout(self._services.state_timeout_seconds):
                    reservation = await self._services.ledger.reserve(
                        self._request,
                        ordinal=held.ordinal,
                        amount_usd=target.reservation_usd,
                        expires_at=reservation_expiry(
                            datetime.now(UTC), seconds=self._services.lease_ttl_seconds
                        ),
                    )
            except Exception as exc:
                if isinstance(exc, TimeoutError):
                    self.database_timed_out = True
                logger.error("budget reservation failed (%s)", type(exc).__name__)
                await self._release_admission(held)
                raise unavailable("Budgets are temporarily unavailable.") from exc
            if reservation.status is ReservationStatus.DENIED:
                await self._release_admission(held)
                held.admission = None
                return await self._skip(held, SkipReason.BUDGET_INSUFFICIENT, 0)
            if reservation.status is ReservationStatus.RESERVED:
                held.reservation = reservation
        return None

    def _observe_circuit(self, deployment_id: UUID, verdict: DeploymentVerdict) -> None:
        if self._metrics is None:
            return
        state = _CIRCUIT_GAUGE.get(verdict, CIRCUIT_CLOSED)
        self._metrics.circuit_state.labels(deployment_id=str(deployment_id)).set(state)

    async def _skip(self, held: _Held, reason: SkipReason, retry_after: int) -> SkipReason:
        self.totals.skipped.append((reason, retry_after))
        if self._metrics is not None:
            provider = provider_label(held.target.provider)
            self._metrics.attempts.labels(provider=provider, error_class=code_label(reason)).inc()
            if reason.value in _BUDGET_SCOPE:
                self._metrics.budget_rejections.labels(scope=_BUDGET_SCOPE[reason.value]).inc()
            elif reason.value in _LIMIT_SKIPS:
                self._metrics.rate_limit_rejections.labels(scope="deployment").inc()
        await self._write(
            AttemptRecord(
                id=uuid4(),
                request=self._request,
                ordinal=held.ordinal,
                kind=held.kind.value,
                outcome="skipped",
                alias=held.target.alias,
                deployment_id=held.target.deployment.deployment_id,
                provider=held.target.provider,
                usage_status="none",
                started_at=held.started_at,
                error_type=reason.value,
            ),
            None,
        )
        return reason

    async def _release_admission(self, held: _Held) -> None:
        deployment_id = held.target.deployment.deployment_id
        if held.admission is not None and deployment_id is not None:
            await self._services.coordinator.finish_deployment(
                deployment_id, held.admission, Outcome.NEUTRAL
            )

    # --- closing an attempt -----------------------------------------------------

    async def _close(
        self,
        held: _Held,
        *,
        outcome: str,
        health: Outcome,
        usage: Usage | None,
        may_have_used_tokens: bool,
        error_type: str | None,
        response_status: int | None = None,
        dispatched: bool = True,
        last: bool = False,
    ) -> None:
        """Release the deployment's slot, record its health, meter and settle the attempt.

        The ``last`` attempt is not written here but kept for ``close_request``."""
        target = held.target
        try:
            async with asyncio.timeout(CLEANUP_SECONDS):
                deployment_id = target.deployment.deployment_id
                if held.admission is not None and deployment_id is not None:
                    await self._services.coordinator.finish_deployment(
                        deployment_id, held.admission, health if dispatched else Outcome.NEUTRAL
                    )
        except TimeoutError:
            logger.warning("releasing a deployment slot timed out; it will expire")

        usage_record, cost = self._meter(target, usage, may_have_used_tokens and dispatched)
        if cost is not None:
            self.totals.cost_usd += cost.amount_usd
            self.totals.cost_uncertain = self.totals.cost_uncertain or cost.uncertain
        if usage_record is not None and usage_record.total_tokens is not None:
            self.totals.tokens += usage_record.total_tokens
        ended = time.monotonic()
        self._observe_attempt(held, outcome=outcome, error_type=error_type, ended=ended)
        if cost is not None and self._metrics is not None:
            self._metrics.add_cost(cost.amount_usd, uncertain=cost.uncertain)
        record = AttemptRecord(
            id=uuid4(),
            request=self._request,
            ordinal=held.ordinal,
            kind=held.kind.value,
            outcome=outcome,
            alias=target.alias,
            deployment_id=target.deployment.deployment_id,
            provider=target.provider,
            usage_status=(
                "none"
                if usage_record is None
                else "reported"
                if usage_record.confidence == "reported"
                else "uncertain"
            ),
            started_at=held.started_at,
            ended_at=datetime.now(UTC),
            response_status=response_status,
            error_type=error_type,
            first_byte_ms=held.first_byte_ms,
            duration_ms=int((ended - held.started) * 1000),
            usage=usage_record,
            cost=cost,
        )
        if last:
            self.last_attempt = LastAttempt(record, held.reservation)
        else:
            await self._write(record, held.reservation)

    def _observe_attempt(
        self, held: _Held, *, outcome: str, error_type: str | None, ended: float
    ) -> None:
        if self._metrics is None:
            return
        provider = provider_label(held.target.provider)
        error_class = "none" if outcome == "succeeded" else code_label(error_type or outcome)
        self._metrics.attempts.labels(provider=provider, error_class=error_class).inc()
        if held.upstream_first_byte_seconds is not None:
            self._metrics.first_token_seconds.labels(provider=provider).observe(
                held.upstream_first_byte_seconds
            )
        if held.dispatched_at is not None:
            self._metrics.upstream_seconds.labels(provider=provider).observe(
                ended - held.dispatched_at
            )

    def _meter(
        self, target: Target, usage: Usage | None, may_have_used_tokens: bool
    ) -> tuple[UsageRecord | None, CostRecord | None]:
        """Usage and cost with provenance (SPEC.md section 14.1).

        Reported usage is priced with the deployment's rate card version. An attempt
        that may have used tokens without reporting them is charged its reservation
        upper bound, marked uncertain, so a budget is never under-counted.
        """
        rate_card_id = target.governance.rate_card_id
        if (
            usage is not None
            and usage.source is UsageSource.REPORTED
            and usage.prompt_tokens is not None
            and usage.completion_tokens is not None
        ):
            record = UsageRecord(
                input_tokens=usage.prompt_tokens,
                output_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens
                if usage.total_tokens is not None
                else usage.prompt_tokens + usage.completion_tokens,
                source="provider_reported",
                confidence="reported",
            )
            if target.rate is None:
                return record, None
            amount = cost_usd(
                target.rate,
                input_tokens=usage.prompt_tokens,
                output_tokens=usage.completion_tokens,
            )
            return record, CostRecord(
                amount_usd=amount,
                source="calculated_from_reported_usage",
                uncertain=False,
                rate_card_id=rate_card_id,
            )
        if not may_have_used_tokens:
            return None, None
        record = UsageRecord(
            input_tokens=target.input_tokens,
            output_tokens=target.reservation_output_tokens,
            total_tokens=target.input_tokens + target.reservation_output_tokens,
            source="gateway_upper_bound",
            confidence="upper_bound",
        )
        if target.reservation_usd is None:
            return record, None
        return record, CostRecord(
            amount_usd=target.reservation_usd,
            source="reservation_upper_bound",
            uncertain=True,
            rate_card_id=rate_card_id,
        )

    async def _write(self, attempt: AttemptRecord, reservation: Reservation | None) -> None:
        """Record an attempt. A failure here never fails the response: an unsettled
        reservation is reconciled at its upper bound when it expires."""
        if self.database_timed_out:
            logger.error(
                "request_id=%s attempt=%d was not recorded: the database did not answer",
                self._request.request_id,
                attempt.ordinal,
            )
            return
        try:
            async with asyncio.timeout(self._services.state_timeout_seconds):
                await self._services.ledger.record_attempt(attempt, reservation)
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                self.database_timed_out = True
            logger.error(
                "request_id=%s attempt=%d could not be recorded (%s)",
                self._request.request_id,
                attempt.ordinal,
                type(exc).__name__,
            )


async def close_request(
    ledger: Ledger,
    request: RequestStart,
    end: RequestEnd,
    *,
    timeout_seconds: float,
    runner: AttemptRunner | None = None,
) -> None:
    """Record a request's outcome, with the attempt that ended it.

    A failure here is logged; the response stands. Nothing is tried when one of the
    request's database calls already timed out: the database is not answering, and a
    request waits out at most one database timeout (ADR 0044). The request then stays in
    progress, as any request the database lost, and an unsettled reservation is reconciled
    at its upper bound when it expires.
    """
    last = runner.last_attempt if runner is not None else None
    if runner is not None and runner.database_timed_out:
        logger.error(
            "request_id=%s was not closed in the ledger: the database did not answer",
            request.request_id,
        )
        return
    try:
        with anyio.CancelScope(shield=True):
            async with asyncio.timeout(timeout_seconds):
                try:
                    await ledger.finish(request, end, last)
                except Exception as exc:
                    if last is None:
                        raise
                    # The request can still be closed without its last attempt.
                    logger.error(
                        "request_id=%s attempt=%d could not be recorded (%s)",
                        request.request_id,
                        last.record.ordinal,
                        type(exc).__name__,
                    )
                    await ledger.finish(request, end)
    except Exception as exc:
        logger.error(
            "request_id=%s could not be closed in the ledger (%s)",
            request.request_id,
            type(exc).__name__,
        )


def attempt_ids(targets: Sequence[Target]) -> list[UUID | None]:
    """The deployment ids of a plan, in order (for logs and tests)."""
    return [target.deployment.deployment_id for target in targets]
