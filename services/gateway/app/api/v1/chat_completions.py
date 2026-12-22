"""POST /v1/chat/completions: the gateway hot path (SPEC.md sections 5.2 to 5.6, 7, 8, 14).

authenticate -> the key's limits -> validate -> resolve the alias -> take the
routing snapshot -> decide -> open the request record -> attempts (admission,
budget reservation, call, metering; retry or fall back before the first byte)
-> return JSON, or relay SSE -> close the request record.

The request, its routing decision, its attempts, their usage and cost and the
budget reservations are not best effort: they are written on the request path
(``app/metering/ledger.py``), and a request that cannot be recorded is not served.
When the project names a shadow policy, what it would have chosen is computed and
recorded off the response path, without any upstream call (observe mode, SPEC.md
section 7.10); where an approval covers it, a sampled request is also sent to that
choice once the served answer is ready (live shadow, ADR 0048).
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import anyio
from adaptive_router import Decision, PolicyConfigurationError, decide, estimate_input_tokens
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app.auth.dependency import AuthContext, authenticate
from app.coordination.admission import KeyHold, admit_key
from app.coordination.state import Coordinator
from app.errors import ErrorCode, ErrorResponse, GatewayError
from app.execution import attempts, collect, stream
from app.metering.ledger import Ledger, RequestEnd, RequestStart, RequestStatus
from app.metrics import (
    GatewayMetrics,
    code_label,
    provider_label,
    strategy_label,
    task_class_label,
)
from app.providers.base import (
    ChatRequest,
    Message,
    UnsupportedFeatureError,
    Usage,
    UsageSource,
)
from app.request_id import get_request_id, received_at
from app.request_validation.aliases import (
    TASK_CLASS_HEADER,
    ResolvedModel,
    bind_alias,
    parse_model,
)
from app.routing.decision_record import ServedDecision
from app.routing.live_shadow import LiveShadow, LiveShadowItem, ServedRoute, is_sampled
from app.routing.recorder import (
    DecisionRecorder,
    OutputObservation,
    ShadowEvaluation,
    new_route_id,
)
from app.routing.service import (
    POLICY_HEADER,
    RoutingService,
    assign_policy,
    explain_ineligible,
    policy_name_from_header,
    routing_request,
    unavailable,
)
from app.routing.snapshot import PolicyRef
from app.settings import Settings
from app.wire import ChatCompletionRequest, ChatCompletionResponse

logger = logging.getLogger("tenax.gateway.access")

router = APIRouter(prefix="/v1", tags=["chat"])

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# Errors that refuse a request before any upstream call, by rule rather than failure.
_REJECTIONS = frozenset(
    {
        ErrorCode.NO_ELIGIBLE_DEPLOYMENT,
        ErrorCode.BUDGET_EXCEEDED,
        ErrorCode.UNSUPPORTED_FEATURE,
    }
)


def _to_chat_request(body: ChatCompletionRequest) -> ChatRequest:
    return ChatRequest(
        messages=tuple(Message(role=m.role, content=m.content) for m in body.messages),
        max_tokens=body.max_tokens,
        temperature=body.temperature,
        top_p=body.top_p,
        stream=body.stream,
        include_usage=bool(body.stream_options and body.stream_options.include_usage),
    )


def _log(
    *,
    request_id: str,
    auth: AuthContext,
    resolved: ResolvedModel,
    deployment: str | None,
    policy: PolicyRef | None,
    reason: str | None,
    streamed: bool,
    started: float,
    outcome: str,
    attempt_count: int | None = None,
    detail: str | None = None,
    chunks: int | None = None,
    usage: str | None = None,
) -> None:
    """One metadata-only line per request. Never content, never credentials."""
    logger.info(
        "request_id=%s project_id=%s key=%s alias=%s kind=%s task_class=%s policy=%s "
        "reason=%s deployment=%s stream=%s outcome=%s attempts=%s duration_ms=%d%s%s%s",
        request_id,
        auth.project_id,
        auth.key_prefix,
        resolved.requested,
        resolved.kind,
        resolved.task_class,
        f"{policy.name}@{policy.version}" if policy else "-",
        reason or "-",
        deployment or "-",
        str(streamed).lower(),
        outcome,
        attempt_count if attempt_count is not None else "-",
        round((time.monotonic() - started) * 1000),
        f" chunks={chunks}" if chunks is not None else "",
        f" usage={usage}" if usage is not None else "",
        f" detail={detail!r}" if detail else "",
    )


def _route_headers(
    *, route_id: str, policy: PolicyRef, provider: str, alias: str, expose_details: bool
) -> dict[str, str]:
    """SPEC.md section 5.5. Naming the upstream is opt-in; the route is always opaque.

    ``x-tenax-model`` names the alias that *served* the request, which after a
    fallback is not the one the router chose first.
    """
    headers = {
        "x-tenax-route-id": route_id,
        "x-tenax-policy-version": f"{policy.name}@{policy.version}",
    }
    if expose_details:
        headers["x-tenax-provider"] = provider
        headers["x-tenax-model"] = alias
    return headers


def _observe_output(
    recorder: DecisionRecorder,
    *,
    auth: AuthContext,
    task_class: str,
    deployment_id: UUID | None,
    usage: Usage | None,
) -> None:
    """Feed the output-token rolling average (SPEC.md section 7.4).

    Only provider-reported usage counts. Estimated or unknown usage, which is
    what an interrupted stream leaves, is not a measurement.
    """
    if deployment_id is None or usage is None or usage.source is not UsageSource.REPORTED:
        return
    if usage.completion_tokens is None or usage.completion_tokens < 0:
        return
    recorder.submit(
        OutputObservation(
            org_id=auth.org_id,
            project_id=auth.project_id,
            task_class=task_class,
            deployment_id=deployment_id,
            output_tokens=usage.completion_tokens,
        )
    )


def _served_record(
    decision: Decision,
    *,
    route_id: UUID,
    request_id: str,
    auth: AuthContext,
    policy: PolicyRef,
    deployment_id: UUID | None,
) -> ServedDecision:
    explanation = decision.to_dict(policy_version=policy.version)
    return ServedDecision(
        route_id=route_id,
        request_id=request_id,
        org_id=auth.org_id,
        project_id=auth.project_id,
        policy_version_id=policy.version_id,
        task_class=decision.task_class,
        strategy=decision.strategy,
        selected_alias=decision.selected,
        selected_deployment_id=deployment_id,
        reason=decision.selection_reason,
        schema_version=decision.schema_version,
        explanation=explanation,
        margin=explanation.get("margin"),
        evaluation_ms=decision.evaluation_ms,
    )


async def _begin(
    ledger: Ledger, start: RequestStart, decision: ServedDecision, *, timeout_seconds: float
) -> None:
    """Open the request's record, with its decision. Without it the request is not
    served (fail closed), so every governed request has its decision (ADR 0034)."""
    try:
        async with asyncio.timeout(timeout_seconds):
            await ledger.begin(start, decision)
    except Exception as exc:
        logger.error("request record unavailable (%s)", type(exc).__name__)
        raise unavailable("Metering is temporarily unavailable.") from exc


async def _finish(
    ledger: Ledger,
    start: RequestStart,
    end: RequestEnd,
    *,
    timeout_seconds: float,
    runner: attempts.AttemptRunner | None = None,
) -> None:
    """Close the request's record. A failure here is logged; the response stands.

    Not tried when one of the request's attempt records already timed out: the
    database is not answering, and a request waits out at most one database timeout
    (ADR 0044). The record stays in progress, as for any request the database lost."""
    if runner is not None and runner.database_timed_out:
        logger.error(
            "request_id=%s was not closed in the ledger: the database did not answer",
            start.request_id,
        )
        return
    try:
        with anyio.CancelScope(shield=True):
            async with asyncio.timeout(timeout_seconds):
                await ledger.finish(start, end)
    except Exception as exc:
        logger.error(
            "request_id=%s could not be closed in the ledger (%s)",
            start.request_id,
            type(exc).__name__,
        )


def _end(
    status: RequestStatus,
    start: RequestStart,
    totals: attempts.Totals | None,
    *,
    error_code: str | None = None,
) -> RequestEnd:
    now = datetime.now(UTC)
    served = totals.served if totals is not None else None
    return RequestEnd(
        status=status,
        ended_at=now,
        duration_ms=max(0, int((now - start.started_at).total_seconds() * 1000)),
        attempt_count=totals.dispatched if totals is not None else 0,
        error_code=error_code,
        served_alias=served.alias if served is not None else None,
        served_deployment_id=served.deployment.deployment_id if served is not None else None,
        cost_usd=totals.cost_usd if totals is not None and totals.dispatched else None,
        cost_uncertain=totals.cost_uncertain if totals is not None else False,
    )


@router.post(
    "/chat/completions",
    response_model=ChatCompletionResponse,
    response_model_exclude_unset=True,
    summary="Create a chat completion",
    openapi_extra={
        "parameters": [
            {
                "name": TASK_CLASS_HEADER,
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": "The request's task class, if not in the model name "
                "(`tenax/<task-class>`). Must be on the project's whitelist; if both are "
                "given they must agree. Default `general`.",
            },
            {
                "name": POLICY_HEADER,
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": "Name of one of the project's active routing policies. "
                "Default: the project's default policy. Unknown: `POLICY_NOT_FOUND`.",
            },
        ]
    },
    responses={
        200: {
            "description": "A chat completion, or with `stream: true` a `text/event-stream` "
            "of `chat.completion.chunk` events ending in `data: [DONE]`. A stream that "
            'fails after it began ends with a `data: {"error": ...}` event (code '
            "`STREAM_INTERRUPTED`) and no `[DONE]`; it is never continued by another model. "
            "Headers: `x-tenax-request-id`, `x-tenax-route-id` (opaque), "
            "`x-tenax-policy-version` (`name@version`) and, when the gateway is configured "
            "to expose it, `x-tenax-provider` and `x-tenax-model` (the alias that served the "
            "request, after any fallback).",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        400: {"model": ErrorResponse, "description": "Invalid or unsupported request"},
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        403: {"model": ErrorResponse, "description": "The key may not call inference"},
        404: {
            "model": ErrorResponse,
            "description": "Unknown model alias (`UNKNOWN_MODEL_ALIAS`) or no active "
            "routing policy (`POLICY_NOT_FOUND`)",
        },
        413: {"model": ErrorResponse, "description": "Request body too large"},
        422: {
            "model": ErrorResponse,
            "description": "`NO_ELIGIBLE_DEPLOYMENT`: no permitted deployment can serve the "
            "request under the policy in force. The message lists why each was excluded.",
        },
        429: {
            "model": ErrorResponse,
            "description": "`RATE_LIMITED`: the key's request, token or concurrency limit "
            "(retryable; see `Retry-After`). `BUDGET_EXCEEDED`: a hard budget of the "
            "project cannot cover the request (not retryable until the period resets).",
        },
        502: {"model": ErrorResponse, "description": "The upstream rejected the request"},
        503: {
            "model": ErrorResponse,
            "description": "The upstream is unavailable (after any retries and fallback), or "
            "the gateway cannot govern the request right now (routing, rate-limit or "
            "metering state unavailable). Retryable.",
        },
        504: {"model": ErrorResponse, "description": "The upstream timed out"},
    },
)
async def create_chat_completion(
    request: Request,
    body: ChatCompletionRequest,
    auth: Annotated[AuthContext, Depends(authenticate)],
) -> Response:
    """Send a chat request to the model the routing policy chooses for `model`.

    `model` is `tenax/auto`, `tenax/<task-class>` or an alias from `GET /v1/models`.
    `x-tenax-policy` names one of the project's active policies; without it the
    project's default policy applies. Parameters outside the documented subset
    are rejected, not ignored.
    """
    settings: Settings = request.app.state.settings
    coordinator: Coordinator = request.app.state.coordinator

    if body.stream_options is not None and not body.stream:
        raise GatewayError(
            ErrorCode.INVALID_REQUEST, "stream_options is only allowed when stream is true."
        )
    chat = _to_chat_request(body)

    # The key's own limits come first, so a key over its limit costs almost nothing.
    input_chars = sum(len(message.content) for message in chat.messages)
    try:
        hold = await admit_key(
            coordinator,
            key_id=auth.key_id,
            limits=auth.limits,
            tokens=estimate_input_tokens(input_chars).tokens + (chat.max_tokens or 0),
            timeout_seconds=settings.redis_timeout_seconds,
        )
    except GatewayError as error:
        if error.code is ErrorCode.RATE_LIMITED:
            metrics: GatewayMetrics = request.app.state.metrics
            metrics.rate_limit_rejections.labels(scope="key").inc()
        raise
    handed_off = False
    try:
        response = await _serve(request, body, chat, auth, hold)
        # A stream releases the key's hold when it ends, not when its headers are sent.
        handed_off = isinstance(response, stream.RelayResponse)
        return response
    finally:
        if not handed_off:
            with anyio.CancelScope(shield=True):
                await hold.release(tokens_used=0, timeout_seconds=settings.redis_timeout_seconds)


async def _serve(
    request: Request,
    body: ChatCompletionRequest,
    chat: ChatRequest,
    auth: AuthContext,
    hold: KeyHold,
) -> Response:
    started = time.monotonic()
    started_at = datetime.now(UTC)
    request_id = get_request_id(request)
    settings: Settings = request.app.state.settings
    routing: RoutingService = request.app.state.routing
    recorder: DecisionRecorder = request.app.state.recorder
    metrics: GatewayMetrics = request.app.state.metrics
    ledger: Ledger = request.app.state.ledger
    services: attempts.Services = request.app.state.attempt_services
    state_timeout = settings.routing_state_timeout_seconds

    policy_name = policy_name_from_header(request.headers.get(POLICY_HEADER))
    parsed = parse_model(
        body.model,
        header_task_class=request.headers.get(TASK_CLASS_HEADER),
        project_task_classes=auth.task_classes,
    )

    # The project's catalog, the policy in force, the evidence, which circuits are
    # open and what the budgets have left, read together.
    snapshot = await routing.snapshot(
        auth.project_id, policy_name=policy_name, task_class=parsed.task_class
    )
    catalog = snapshot.catalog
    resolved = bind_alias(parsed, catalog)  # an unknown explicit alias is a 404 here

    # A caller who named a deployment is told plainly when it cannot do what they
    # asked (a capability error), rather than being given a policy verdict.
    named = resolved.deployment
    if named is not None:
        try:
            request.app.state.providers[named.provider_type].validate_capabilities(chat, named)
        except UnsupportedFeatureError as exc:
            raise GatewayError(
                ErrorCode.UNSUPPORTED_FEATURE,
                f"The model alias {resolved.requested!r} does not support {exc.feature}.",
            ) from exc

    served_policy = snapshot.served
    if served_policy is None:  # snapshot() raises POLICY_NOT_FOUND; this is belt and braces
        raise GatewayError(ErrorCode.POLICY_NOT_FOUND, "No routing policy applies to this request.")
    # Under a canary, a share of the requests is decided by the candidate version.
    assignment = assign_policy(
        snapshot, served_policy, request_id=request_id, explicit=named is not None
    )
    served_policy = assignment.policy
    policy = served_policy.ref

    features = routing_request(
        chat, task_class=resolved.task_class, explicit_alias=named.alias if named else None
    )
    try:
        decision = decide(routing.inputs(snapshot, served_policy, features))
    except PolicyConfigurationError as exc:
        logger.error("policy %s@%s is not usable: %s", policy.name, policy.version, exc)
        raise GatewayError(
            ErrorCode.INTERNAL_ERROR, "The routing policy could not be applied."
        ) from exc

    selected_deployment = catalog.get(decision.selected) if decision.selected else None
    selected_id = selected_deployment.deployment_id if selected_deployment else None
    route_id = new_route_id()
    served_record = _served_record(
        decision,
        route_id=route_id,
        request_id=request_id,
        auth=auth,
        policy=policy,
        deployment_id=selected_id,
    )
    metrics.routing_seconds.observe(decision.evaluation_ms / 1000)
    # Observe mode: what the shadow policy would have chosen, from this same
    # snapshot. It is computed and stored off this request, and a request that
    # named its deployment has no routing choice to compare.
    if snapshot.shadow is not None and named is None:
        shadow_features = routing_request(chat, task_class=resolved.task_class, explicit_alias=None)
        recorder.submit(
            ShadowEvaluation(
                request_id=request_id,
                org_id=auth.org_id,
                project_id=auth.project_id,
                served_alias=decision.selected,
                served_deployment_id=selected_id,
                policy=snapshot.shadow.ref,
                inputs=routing.inputs(snapshot, snapshot.shadow, shadow_features),
                deployment_ids={
                    d.alias: d.deployment_id
                    for d in catalog.deployments
                    if d.deployment_id is not None
                },
            )
        )

    # The request's durable record shares its id with the routing decision.
    start = RequestStart(
        id=route_id,
        request_id=request_id,
        org_id=auth.org_id,
        project_id=auth.project_id,
        key_id=auth.key_id,
        policy_version_id=policy.version_id,
        requested_model=body.model,
        task_class=resolved.task_class,
        streamed=chat.stream,
        started_at=started_at,
        canary_id=assignment.canary_id,
        canary_arm=assignment.arm,
    )
    await _begin(ledger, start, served_record, timeout_seconds=state_timeout)
    # From here the request is governed and recorded: its outcome is counted with its
    # strategy by ``log`` below, not as a refusal.
    request.scope.setdefault("state", {})["governed"] = True

    def log(
        *,
        outcome: str,
        deployment: str | None = None,
        attempt_count: int | None = None,
        detail: str | None = None,
        chunks: int | None = None,
        usage: str | None = None,
    ) -> None:
        _log(
            request_id=request_id,
            auth=auth,
            resolved=resolved,
            deployment=deployment,
            policy=policy,
            reason=decision.selection_reason,
            streamed=chat.stream,
            started=started,
            outcome=outcome,
            attempt_count=attempt_count,
            detail=detail,
            chunks=chunks,
            usage=usage,
        )
        metrics.requests.labels(
            status=code_label(outcome),
            strategy=strategy_label(decision.strategy),
            task_class=task_class_label(resolved.task_class),
        ).inc()

    def observe_overhead(totals: attempts.Totals) -> None:
        """Gateway time around the upstream, for requests served on their first attempt
        (a retry's backoff is neither the gateway's nor the upstream's time)."""
        if totals.dispatched != 1 or totals.skipped or totals.upstream_first_byte_seconds is None:
            return
        overhead = time.monotonic() - received_at(request, default=started)
        overhead -= totals.upstream_first_byte_seconds
        metrics.overhead_seconds.labels(stream=str(chat.stream).lower()).observe(max(0.0, overhead))

    sampled = named is None and is_sampled(snapshot, request_id)

    def try_shadow(totals: attempts.Totals, *, succeeded: bool, answer: str | None = None) -> None:
        """Queue a sampled request for its live shadow call. Never waits, never fails."""
        shadow, approval = snapshot.shadow, snapshot.live_shadow
        if not sampled or shadow is None or approval is None or totals.dispatched == 0:
            return
        route = totals.served
        first_byte = totals.upstream_first_byte_seconds
        live_shadow: LiveShadow = request.app.state.live_shadow
        live_shadow.submit(
            LiveShadowItem(
                request_id=request_id,
                org_id=auth.org_id,
                project_id=auth.project_id,
                approval=approval,
                snapshot=snapshot,
                served_policy=served_policy,
                shadow_policy=shadow,
                features=features,
                chat=chat,
                served=ServedRoute(
                    alias=route.alias if route else decision.selected,
                    deployment_id=route.deployment.deployment_id if route else selected_id,
                    succeeded=succeeded,
                    latency_ms=None if first_byte is None else int(first_byte * 1000),
                    cost_usd=totals.cost_usd,
                    cost_uncertain=totals.cost_uncertain,
                    answer=answer,
                ),
                queued_at=time.monotonic(),
            )
        )

    if decision.selected is None:
        error = explain_ineligible(
            decision,
            policy_name=policy.name,
            version=policy.version,
            circuit_cooldown_seconds=settings.circuit_cooldown_seconds,
        )
        await _finish(
            ledger,
            start,
            _end(RequestStatus.REJECTED, start, None, error_code=error.code.value),
            timeout_seconds=state_timeout,
        )
        log(outcome=error.code.value.lower())
        raise error

    runner: attempts.AttemptRunner | None = None
    try:
        # The routed choice and, when the policy allows, its eligible backups, under
        # the one policy version this request was decided with.
        targets = attempts.plan_targets(
            decision,
            catalog,
            served_policy.document,
            chat,
            request.app.state.providers,
            explicit=named is not None,
        )
        runner = attempts.AttemptRunner(
            services,
            request=start,
            chat=chat,
            targets=targets,
            policy=attempts.RetryPolicy.of(
                served_policy.document, backoff_seconds=settings.retry_backoff_seconds
            ),
        )
        if not chat.stream:
            target, result = await runner.complete()
        else:
            opened = await runner.open_stream()
    except GatewayError as error:
        totals = runner.totals if runner is not None else None
        rejected = error.code in _REJECTIONS and (totals is None or totals.dispatched == 0)
        await _finish(
            ledger,
            start,
            _end(
                RequestStatus.REJECTED if rejected else RequestStatus.FAILED,
                start,
                totals,
                error_code=error.code.value,
            ),
            timeout_seconds=state_timeout,
            runner=runner,
        )
        await hold.release(
            tokens_used=totals.tokens if totals is not None else 0,
            timeout_seconds=settings.redis_timeout_seconds,
        )
        log(
            outcome=error.code.value.lower(),
            attempt_count=totals.dispatched if totals is not None else 0,
        )
        if totals is not None:
            try_shadow(totals, succeeded=False)
        raise
    except BaseException:
        # The client went away (or the server is stopping) before a response began.
        totals = runner.totals if runner is not None else None
        await _finish(
            ledger,
            start,
            _end(RequestStatus.CANCELLED, start, totals, error_code=None),
            timeout_seconds=state_timeout,
            runner=runner,
        )
        with anyio.CancelScope(shield=True):
            await hold.release(
                tokens_used=totals.tokens if totals is not None else 0,
                timeout_seconds=settings.redis_timeout_seconds,
            )
        raise

    if not chat.stream:
        totals = runner.totals
        await _finish(
            ledger,
            start,
            _end(RequestStatus.SUCCEEDED, start, totals),
            timeout_seconds=state_timeout,
            runner=runner,
        )
        _observe_output(
            recorder,
            auth=auth,
            task_class=resolved.task_class,
            deployment_id=target.deployment.deployment_id,
            usage=result.usage,
        )
        await hold.release(
            tokens_used=totals.tokens, timeout_seconds=settings.redis_timeout_seconds
        )
        log(
            outcome="ok",
            deployment=target.alias,
            attempt_count=totals.dispatched,
            usage=result.usage.source.value,
        )
        observe_overhead(totals)
        if sampled:
            try_shadow(totals, succeeded=True, answer=collect.message_text(result.payload))
        return JSONResponse(
            result.payload,
            headers=_route_headers(
                route_id=f"rt_{route_id.hex}",
                policy=policy,
                provider=target.provider,
                alias=target.alias,
                expose_details=settings.expose_route_details,
            ),
        )

    served = opened.target
    committed_runner = runner

    async def finish(outcome: stream.StreamOutcome) -> None:
        label = await committed_runner.finish_stream(opened, outcome)
        totals = committed_runner.totals
        status = {
            "succeeded": RequestStatus.SUCCEEDED,
            "cancelled": RequestStatus.CANCELLED,
        }.get(label, RequestStatus.INTERRUPTED)
        await _finish(
            ledger,
            start,
            _end(
                status,
                start,
                totals,
                error_code=None if outcome.completed else ErrorCode.STREAM_INTERRUPTED.value,
            ),
            timeout_seconds=state_timeout,
            runner=committed_runner,
        )
        if outcome.completed:
            # Only a stream that ran to its end has usage worth learning from.
            _observe_output(
                recorder,
                auth=auth,
                task_class=resolved.task_class,
                deployment_id=served.deployment.deployment_id,
                usage=outcome.usage,
            )
        await hold.release(
            tokens_used=totals.tokens, timeout_seconds=settings.redis_timeout_seconds
        )
        usage = outcome.usage.source if outcome.usage else UsageSource.UNAVAILABLE
        if not outcome.completed and not outcome.client_disconnected:
            metrics.stream_interruptions.labels(provider=provider_label(served.provider)).inc()
        log(
            outcome="ok"
            if outcome.completed
            else "client_disconnected"
            if outcome.client_disconnected
            else "interrupted",
            deployment=served.alias,
            attempt_count=totals.dispatched,
            detail=outcome.failure,
            chunks=outcome.chunks,
            usage=usage.value,
        )
        if not outcome.client_disconnected:
            try_shadow(totals, succeeded=outcome.completed)

    finisher = stream.Finish(finish)
    body_iterator = stream.relay(
        opened.first,
        opened.events,
        request_id=request_id,
        include_usage=chat.include_usage,
        max_seconds=settings.stream_max_seconds,
        outcome=stream.StreamOutcome(),
        on_finish=finisher,
    )
    headers = _route_headers(
        route_id=f"rt_{route_id.hex}",
        policy=policy,
        provider=served.provider,
        alias=served.alias,
        expose_details=settings.expose_route_details,
    )
    # The headers and first chunk are about to go out: the gateway's part is done.
    observe_overhead(committed_runner.totals)
    return stream.RelayResponse(
        body_iterator,
        events=opened.events,
        finish=finisher,
        headers={**_SSE_HEADERS, **headers},
    )
