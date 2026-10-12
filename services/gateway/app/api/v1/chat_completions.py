"""POST /v1/chat/completions: the gateway hot path (SPEC.md sections 5.2 to 5.6, 7).

authenticate -> validate -> resolve the alias -> take the routing snapshot ->
decide -> call the provider -> return JSON, or relay SSE.

There is one attempt: AdaptiveRouter chooses the deployment, and failover among
the other eligible ones arrives in Phase 4. The decision is recorded off the
response path, and when the project names a shadow policy its decision is
recorded too, without any upstream call (observe mode, SPEC.md section 7.10).
"""

import logging
import time
from dataclasses import replace
from typing import Annotated
from uuid import UUID

from adaptive_router import Decision, PolicyConfigurationError, decide
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.responses import Response
from tenax_security.vault import CredentialOpener, VaultError, credential_context

from app.auth.dependency import AuthContext, authenticate
from app.errors import ErrorCode, ErrorResponse, GatewayError
from app.execution import dispatcher, stream
from app.providers.base import (
    ChatRequest,
    Deployment,
    Message,
    ProviderAdapter,
    ProviderError,
    UnsupportedFeatureError,
    Usage,
    UsageSource,
)
from app.request_id import get_request_id
from app.request_validation.aliases import (
    TASK_CLASS_HEADER,
    ResolvedModel,
    bind_alias,
    parse_model,
)
from app.routing.recorder import (
    DecisionRecorder,
    OutputObservation,
    ServedDecision,
    ShadowEvaluation,
    new_route_id,
)
from app.routing.service import (
    POLICY_HEADER,
    RoutingService,
    explain_ineligible,
    policy_name_from_header,
    routing_request,
    with_policy_timeouts,
)
from app.routing.snapshot import PolicyRef
from app.settings import Settings
from app.wire import ChatCompletionRequest, ChatCompletionResponse

logger = logging.getLogger("tenax.gateway.access")

router = APIRouter(prefix="/v1", tags=["chat"])

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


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
    detail: str | None = None,
    chunks: int | None = None,
    usage: str | None = None,
) -> None:
    """One metadata-only line per request. Never content, never credentials."""
    logger.info(
        "request_id=%s project_id=%s key=%s alias=%s kind=%s task_class=%s policy=%s "
        "reason=%s deployment=%s stream=%s outcome=%s duration_ms=%d%s%s%s",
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
        round((time.monotonic() - started) * 1000),
        f" chunks={chunks}" if chunks is not None else "",
        f" usage={usage}" if usage is not None else "",
        f" detail={detail!r}" if detail else "",
    )


def _route_headers(
    *, route_id: str, policy: PolicyRef, provider: str, alias: str, expose_details: bool
) -> dict[str, str]:
    """SPEC.md section 5.5. Naming the upstream is opt-in; the route is always opaque."""
    headers = {
        "x-tenax-route-id": route_id,
        "x-tenax-policy-version": f"{policy.name}@{policy.version}",
    }
    if expose_details:
        headers["x-tenax-provider"] = provider
        headers["x-tenax-model"] = alias
    return headers


def _with_credential(opener: CredentialOpener, deployment: Deployment) -> Deployment:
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
        secret = opener.open(
            deployment.sealed_credential,
            context=credential_context(deployment.org_id, deployment.provider_account_id),
        )
    except VaultError:
        logger.error(
            "the credential of provider account %s could not be opened",
            deployment.provider_account_id,
        )
        raise GatewayError(
            ErrorCode.INTERNAL_ERROR, "The provider credential could not be used."
        ) from None
    return replace(deployment, api_key=secret)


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
            "`STREAM_INTERRUPTED`) and no `[DONE]`. Headers: `x-tenax-request-id`, "
            "`x-tenax-route-id` (opaque), `x-tenax-policy-version` (`name@version`) and, "
            "when the gateway is configured to expose it, `x-tenax-provider` and "
            "`x-tenax-model`.",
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
        502: {"model": ErrorResponse, "description": "The upstream rejected the request"},
        503: {"model": ErrorResponse, "description": "The upstream or routing is unavailable"},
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
    started = time.monotonic()
    request_id = get_request_id(request)
    settings: Settings = request.app.state.settings
    routing: RoutingService = request.app.state.routing
    opener: CredentialOpener = request.app.state.opener
    recorder: DecisionRecorder = request.app.state.recorder

    if body.stream_options is not None and not body.stream:
        raise GatewayError(
            ErrorCode.INVALID_REQUEST, "stream_options is only allowed when stream is true."
        )
    policy_name = policy_name_from_header(request.headers.get(POLICY_HEADER))

    parsed = parse_model(
        body.model,
        header_task_class=request.headers.get(TASK_CLASS_HEADER),
        project_task_classes=auth.task_classes,
    )
    chat = _to_chat_request(body)

    # The project's catalog, the policy in force and the evidence, read together.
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
    recorder.submit(
        _served_record(
            decision,
            route_id=route_id,
            request_id=request_id,
            auth=auth,
            policy=policy,
            deployment_id=selected_id,
        )
    )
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

    if decision.selected is None:
        _log(
            request_id=request_id,
            auth=auth,
            resolved=resolved,
            deployment=None,
            policy=policy,
            reason=decision.selection_reason,
            streamed=chat.stream,
            started=started,
            outcome="no_eligible_deployment",
        )
        raise explain_ineligible(decision, policy_name=policy.name, version=policy.version)

    configured = catalog.get(decision.selected)
    if configured is None:  # candidates and deployments are built together
        raise GatewayError(ErrorCode.INTERNAL_ERROR, "The selected deployment is not available.")
    # The policy in force caps the call's timeouts; the same version is kept for the
    # whole request, whatever is activated meanwhile.
    deployment = with_policy_timeouts(configured, served_policy.document)
    adapter: ProviderAdapter = request.app.state.providers[deployment.provider_type]
    try:
        adapter.validate_capabilities(chat, deployment)
    except UnsupportedFeatureError as exc:
        # The router filters on the same capabilities, so this is a defence, not a path.
        raise GatewayError(
            ErrorCode.UNSUPPORTED_FEATURE,
            f"The model alias {deployment.alias!r} does not support {exc.feature}.",
        ) from exc
    # Opened only now, for this one call (SPEC.md section 13.2).
    callable_deployment = _with_credential(opener, deployment)
    prepared = adapter.prepare_request(chat, callable_deployment)

    candidate = catalog.candidates.get(deployment.alias)
    headers = _route_headers(
        route_id=f"rt_{route_id.hex}",
        policy=policy,
        provider=candidate.provider if candidate else "",
        alias=deployment.alias,
        expose_details=settings.expose_route_details,
    )

    def log(
        *,
        streamed: bool,
        outcome: str,
        detail: str | None = None,
        chunks: int | None = None,
        usage: str | None = None,
    ) -> None:
        _log(
            request_id=request_id,
            auth=auth,
            resolved=resolved,
            deployment=deployment.alias,
            policy=policy,
            reason=decision.selection_reason,
            streamed=streamed,
            started=started,
            outcome=outcome,
            detail=detail,
            chunks=chunks,
            usage=usage,
        )

    if not chat.stream:
        try:
            result = await dispatcher.complete(adapter, callable_deployment, prepared)
        except ProviderError as exc:
            log(streamed=False, outcome=str(exc.kind), detail=exc.detail)
            raise dispatcher.to_gateway_error(exc) from exc
        _observe_output(
            recorder,
            auth=auth,
            task_class=resolved.task_class,
            deployment_id=deployment.deployment_id,
            usage=result.usage,
        )
        log(streamed=False, outcome="ok", usage=result.usage.source.value)
        return JSONResponse(result.payload, headers=headers)

    try:
        first, events = await stream.open_stream(adapter, callable_deployment, prepared)
    except ProviderError as exc:
        log(streamed=True, outcome=str(exc.kind), detail=exc.detail)
        raise dispatcher.to_gateway_error(exc) from exc

    def finish(outcome: stream.StreamOutcome) -> None:
        if outcome.completed:
            label = "ok"
            # Only a stream that ran to its end has usage worth learning from.
            _observe_output(
                recorder,
                auth=auth,
                task_class=resolved.task_class,
                deployment_id=deployment.deployment_id,
                usage=outcome.usage,
            )
        elif outcome.client_disconnected:
            label = "client_disconnected"
        else:
            label = "interrupted"
        usage = outcome.usage.source if outcome.usage else UsageSource.UNAVAILABLE
        log(
            streamed=True,
            outcome=label,
            detail=outcome.failure,
            chunks=outcome.chunks,
            usage=usage.value,
        )

    body_iterator = stream.relay(
        first,
        events,
        request_id=request_id,
        include_usage=chat.include_usage,
        max_seconds=settings.stream_max_seconds,
        outcome=stream.StreamOutcome(),
        on_finish=finish,
    )
    return StreamingResponse(
        body_iterator, media_type="text/event-stream", headers={**_SSE_HEADERS, **headers}
    )
