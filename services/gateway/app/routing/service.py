"""The gateway's side of routing: get the snapshot, ask the engine, explain failures.

The engine (``adaptive_router.decide``) is pure. This module is the glue the
handler calls, and it owns the two decisions that are about *serving* rather
than *choosing*:

- A request that cannot be governed is refused. If the routing state cannot be
  read, or the stored policy is unusable, the answer is an error: the request is
  never served ungoverned.
- A request that cannot be satisfied is explained. When nothing is eligible the
  client gets ``NO_ELIGIBLE_DEPLOYMENT`` with the reason codes (they are policy
  vocabulary and the client's own aliases, never upstream detail), unless what
  stands in the way is the budget (``BUDGET_EXCEEDED``) or open circuits
  (``UPSTREAM_UNAVAILABLE``, which is temporary).

Phase 4 adds live state to the snapshot: which deployments' circuit breakers are
open (from Redis) and what the project's hard budgets have left (from the
database). Both are hard constraints the engine applies like any other.
"""

import asyncio
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

from adaptive_router import (
    Arm,
    Decision,
    OutputTokenStats,
    PolicyDocument,
    QualityResult,
    RoutingInputs,
    RoutingRequest,
    assign_arm,
)
from adaptive_router.policies import NAME_PATTERN

from app.catalog import Catalog
from app.coordination.state import CoordinationUnavailable, Coordinator
from app.errors import ErrorCode, GatewayError
from app.providers.base import ChatRequest, Deployment
from app.routing.snapshot import LabState, LoadedPolicy, RoutingSnapshot
from app.routing.store import PolicyDocumentError, RoutingStore

logger = logging.getLogger("tenax.gateway.routing")

POLICY_HEADER = "x-tenax-policy"
_POLICY_NAME = re.compile(NAME_PATTERN)

# How much of an eligibility explanation goes into an error message.
_MAX_REASON_CHARS = 600


def policy_name_from_header(value: str | None) -> str | None:
    """The policy the caller named, validated, or None for the project default."""
    if value is None:
        return None
    candidate = value.strip()
    if _POLICY_NAME.fullmatch(candidate) is None:
        raise GatewayError(
            ErrorCode.INVALID_REQUEST, f"The {POLICY_HEADER} header is not a valid policy name."
        )
    return candidate


def routing_request(
    chat: ChatRequest, *, task_class: str, explicit_alias: str | None
) -> RoutingRequest:
    """The features of a request that routing depends on. Never its content."""
    return RoutingRequest(
        task_class=task_class,
        input_chars=sum(len(message.content) for message in chat.messages),
        needs_streaming=chat.stream,
        roles=frozenset(message.role for message in chat.messages),
        max_tokens=chat.max_tokens,
        explicit_alias=explicit_alias,
        now=datetime.now(UTC),
    )


def with_policy_timeouts(deployment: Deployment, policy: PolicyDocument) -> Deployment:
    """The deployment's timeouts, tightened to the policy's budget (SPEC.md section 7.2).

    The router already excluded candidates *predicted* to miss the deadline; this
    makes the budget real for the call itself, so a deployment that is slower than
    its declared prior cannot run past what the policy allows. A policy can only
    shorten a timeout, never lengthen the deployment's own. Taking the minimum of
    each keeps ``connect < first byte <= deadline`` true.
    """
    return replace(
        deployment,
        connect_timeout_seconds=min(
            deployment.connect_timeout_seconds, policy.reliability.timeout_connect_ms / 1000
        ),
        first_byte_timeout_seconds=min(
            deployment.first_byte_timeout_seconds, policy.reliability.timeout_first_byte_ms / 1000
        ),
        request_deadline_seconds=min(
            deployment.request_deadline_seconds, policy.constraints.deadline_ms / 1000
        ),
    )


@dataclass(frozen=True, slots=True)
class Assignment:
    """The policy version a request is decided under, and the canary arm that is, if any."""

    policy: LoadedPolicy
    canary_id: UUID | None = None
    arm: Arm | None = None


def assign_policy(
    snapshot: RoutingSnapshot, served: LoadedPolicy, *, request_id: str, explicit: bool
) -> Assignment:
    """The baseline, or the candidate for its share of a running canary (ADR 0047).

    A request that names its deployment makes no routing choice, so it is in neither
    arm: counting it would dilute the comparison.
    """
    canary = snapshot.canary
    if canary is None or explicit:
        return Assignment(served)
    arm = assign_arm(str(canary.canary_id), request_id, percent=canary.percent)
    return Assignment(canary.candidate if arm == "candidate" else served, canary.canary_id, arm)


def unavailable(message: str) -> GatewayError:
    """A fail-closed refusal: the gateway cannot govern this request right now."""
    return GatewayError(ErrorCode.INTERNAL_ERROR, message, http_status=503, retryable=True)


class RoutingService:
    def __init__(
        self,
        store: RoutingStore,
        *,
        state_timeout_seconds: float,
        coordinator: Coordinator | None = None,
        coordination_timeout_seconds: float = 0.5,
    ) -> None:
        self._store = store
        self._timeout = state_timeout_seconds
        self._coordinator = coordinator
        self._coordination_timeout = coordination_timeout_seconds

    async def snapshot(
        self, project_id: UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        """The policy in force and its evidence, or the error that explains why not."""
        try:
            async with asyncio.timeout(self._timeout):
                snapshot = await self._store.snapshot(
                    project_id, policy_name=policy_name, task_class=task_class
                )
        except PolicyDocumentError as exc:
            logger.error("unusable policy: %s", exc)
            raise GatewayError(
                ErrorCode.INTERNAL_ERROR, "The routing policy could not be loaded."
            ) from exc
        except Exception as exc:
            # Fail closed: without the policy, nothing is let through.
            logger.error("routing state unavailable (%s)", type(exc).__name__)
            raise unavailable("Routing is temporarily unavailable.") from exc

        if snapshot.served is None:
            if policy_name is not None:
                message = f"There is no active routing policy named {policy_name!r}."
            else:
                message = "This project has no default routing policy."
            raise GatewayError(ErrorCode.POLICY_NOT_FOUND, message)
        return await self._with_circuits(snapshot)

    async def _with_circuits(self, snapshot: RoutingSnapshot) -> RoutingSnapshot:
        """Mark the candidates whose deployment's circuit is open (SPEC.md section 8.3)."""
        catalog = snapshot.catalog
        open_aliases = await self.open_aliases(catalog)
        if not open_aliases:
            return snapshot
        candidates = {
            alias: replace(candidate, circuit_open=True) if alias in open_aliases else candidate
            for alias, candidate in catalog.candidates.items()
        }
        return replace(snapshot, catalog=replace(catalog, candidates=candidates))

    async def open_aliases(self, catalog: Catalog) -> frozenset[str]:
        """The aliases whose deployment's circuit breaker is open. Fails closed."""
        if self._coordinator is None:
            return frozenset()
        by_id = {d.deployment_id: d.alias for d in catalog.deployments if d.deployment_id}
        try:
            async with asyncio.timeout(self._coordination_timeout):
                open_ids = await self._coordinator.open_circuits(by_id)
        except (CoordinationUnavailable, TimeoutError) as exc:
            # Fail closed: health is a hard constraint, and it cannot be checked.
            logger.error("circuit state unavailable (%s)", type(exc).__name__)
            raise unavailable("Routing is temporarily unavailable.") from exc
        return frozenset(by_id[deployment_id] for deployment_id in open_ids)

    async def lab_state(
        self, org_id: UUID, project_id: UUID, task_classes: Sequence[str]
    ) -> LabState | None:
        """A project's catalog and evidence for Tenax Lab, with the same fail-closed rule."""
        try:
            async with asyncio.timeout(self._timeout):
                return await self._store.lab_state(org_id, project_id, task_classes)
        except Exception as exc:
            logger.error("routing state unavailable for lab (%s)", type(exc).__name__)
            raise unavailable("Routing state is temporarily unavailable.") from exc

    async def catalog(self, project_id: UUID) -> Catalog:
        """The project's catalog alone, with the same fail-closed behaviour."""
        try:
            async with asyncio.timeout(self._timeout):
                return await self._store.catalog(project_id)
        except Exception as exc:
            logger.error("catalog unavailable (%s)", type(exc).__name__)
            raise unavailable("Routing is temporarily unavailable.") from exc

    @staticmethod
    def inputs(
        snapshot: RoutingSnapshot, policy: LoadedPolicy, request: RoutingRequest
    ) -> RoutingInputs:
        """The engine's inputs: the snapshot's evidence mapped onto the catalog's aliases.

        Evidence is stored per deployment. An alias that points at a deployment
        inherits that deployment's results and averages; one that points
        elsewhere does not.
        """
        aliases_of: dict[UUID, list[str]] = {}
        for deployment in snapshot.catalog.deployments:
            if deployment.deployment_id is not None:
                aliases_of.setdefault(deployment.deployment_id, []).append(deployment.alias)

        results = tuple(
            QualityResult(
                evaluation_set=record.evaluation_set,
                evaluation_set_version=record.evaluation_set_version,
                deployment_alias=alias,
                capability_version=record.capability_version,
                sample_count=record.sample_count,
                pass_rate=record.pass_rate,
                evaluated_at=record.evaluated_at,
            )
            for record in snapshot.quality_results
            for alias in aliases_of.get(record.deployment_id, ())
        )
        stats = OutputTokenStats(
            by_deployment={
                alias: stat
                for deployment_id, stat in snapshot.output_stats.by_deployment.items()
                for alias in aliases_of.get(deployment_id, ())
            },
            task_class=snapshot.output_stats.task_class,
        )
        return RoutingInputs(
            request=request,
            policy=policy.document,
            candidates=snapshot.catalog.candidates,
            evaluation_sets=snapshot.evaluation_sets,
            quality_results=results,
            output_stats=stats,
            budget_remaining_usd=snapshot.budget_remaining_usd,
        )


def explain_ineligible(
    decision: Decision,
    *,
    policy_name: str,
    version: int,
    circuit_cooldown_seconds: float = 30.0,
) -> GatewayError:
    """Why nothing can serve the request, as the error that fits it best.

    - Some candidate is held back only by open circuits: ``UPSTREAM_UNAVAILABLE``
      (503, retryable), because waiting is the remedy.
    - Some candidate is held back only by the budget: ``BUDGET_EXCEEDED`` (429, not
      retryable until the period resets or the limit is raised).
    - Otherwise ``NO_ELIGIBLE_DEPLOYMENT`` with the reason each candidate was removed.
    """
    only = [frozenset(candidate.reasons) for candidate in decision.candidates]
    if any(reasons == {"CIRCUIT_OPEN"} for reasons in only):
        return GatewayError(
            ErrorCode.UPSTREAM_UNAVAILABLE,
            "The upstream is unavailable.",
            headers={"Retry-After": str(max(1, math.ceil(circuit_cooldown_seconds)))},
        )
    if any(reasons and reasons <= {"BUDGET_INSUFFICIENT", "CIRCUIT_OPEN"} for reasons in only):
        return GatewayError(
            ErrorCode.BUDGET_EXCEEDED,
            "The project's budget has not enough left for this request.",
        )
    parts: list[str] = []
    for candidate in decision.candidates:
        codes = ", ".join(candidate.reasons) or "ineligible"
        parts.append(f"{candidate.alias}: {codes}")
    detail = "; ".join(parts)
    if len(detail) > _MAX_REASON_CHARS:
        detail = detail[: _MAX_REASON_CHARS - 1] + "…"
    return GatewayError(
        ErrorCode.NO_ELIGIBLE_DEPLOYMENT,
        f"No permitted deployment can serve this request under policy "
        f"{policy_name!r} (version {version}) for task class {decision.task_class!r}. {detail}",
    )
