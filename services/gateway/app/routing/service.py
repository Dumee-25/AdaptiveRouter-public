"""The gateway's side of routing: get the snapshot, ask the engine, explain failures.

The engine (``adaptive_router.decide``) is pure. This module is the glue the
handler calls, and it owns the two decisions that are about *serving* rather
than *choosing*:

- A request that cannot be governed is refused. If the routing state cannot be
  read, or the stored policy is unusable, the answer is an error: the request is
  never served ungoverned.
- A request that cannot be satisfied is explained. When nothing is eligible the
  client gets ``NO_ELIGIBLE_DEPLOYMENT`` with the reason codes (they are policy
  vocabulary and the client's own aliases, never upstream detail).
"""

import asyncio
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

from adaptive_router import (
    Decision,
    OutputTokenStats,
    PolicyDocument,
    QualityResult,
    RoutingInputs,
    RoutingRequest,
)
from adaptive_router.policies import NAME_PATTERN

from app.catalog import Catalog
from app.errors import ErrorCode, GatewayError
from app.providers.base import ChatRequest, Deployment
from app.routing.snapshot import LoadedPolicy, RoutingSnapshot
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


class RoutingService:
    def __init__(self, store: RoutingStore, *, state_timeout_seconds: float) -> None:
        self._store = store
        self._timeout = state_timeout_seconds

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
            raise GatewayError(
                ErrorCode.INTERNAL_ERROR,
                "Routing is temporarily unavailable.",
                http_status=503,
                retryable=True,
            ) from exc

        if snapshot.served is None:
            if policy_name is not None:
                message = f"There is no active routing policy named {policy_name!r}."
            else:
                message = "This project has no default routing policy."
            raise GatewayError(ErrorCode.POLICY_NOT_FOUND, message)
        return snapshot

    async def catalog(self, project_id: UUID) -> Catalog:
        """The project's catalog alone, with the same fail-closed behaviour."""
        try:
            async with asyncio.timeout(self._timeout):
                return await self._store.catalog(project_id)
        except Exception as exc:
            logger.error("catalog unavailable (%s)", type(exc).__name__)
            raise GatewayError(
                ErrorCode.INTERNAL_ERROR,
                "Routing is temporarily unavailable.",
                http_status=503,
                retryable=True,
            ) from exc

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
        )


def explain_ineligible(decision: Decision, *, policy_name: str, version: int) -> GatewayError:
    """``NO_ELIGIBLE_DEPLOYMENT`` with the reason each candidate was removed."""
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
