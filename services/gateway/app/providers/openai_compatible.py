"""Adapter for servers that speak the OpenAI Chat Completions protocol.

Covers local servers (Ollama, llama.cpp, vLLM, ...) and the bundled mock-llm.
It is deliberately strict about what comes back: an upstream that returns
something other than a valid completion, or a stream that stops without its
terminator, is an error, never a quiet success.

Not every OpenAI-compatible server implements every feature, so nothing is
assumed: what a deployment supports is declared in its catalog entry
(``Capabilities``) and checked before anything is sent.
"""

import json
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx2
from pydantic import ValidationError

from app.providers.base import (
    ChatRequest,
    Deployment,
    PreparedRequest,
    ProbeOutcome,
    ProviderError,
    ProviderErrorKind,
    ProviderResponse,
    StreamChunk,
    UnsupportedFeatureError,
    Usage,
    UsageSource,
)
from app.providers.http import (
    DEFAULT_MAX_EVENT_BYTES,
    classify_transport_error,
    is_count,
    probe_get,
    read_capped,
    sse_data,
    status_error,
    timeout_for,
)
from app.wire import ChatCompletionResponse

logger = logging.getLogger("tenax.gateway.providers.openai_compatible")

CHAT_COMPLETIONS_PATH = "/v1/chat/completions"
MODELS_PATH = "/v1/models"
# OpenAI's own API, and its regional hosts (eu.api.openai.com, ...).
OPENAI_HOST = "api.openai.com"


def _token_limit_field(base_url: str) -> str:
    """What the server at ``base_url`` calls the limit on output tokens.

    OpenAI deprecated ``max_tokens``, and its reasoning models refuse it with a 400;
    ``max_completion_tokens`` works on all of its chat models. Other servers keep the
    original name: one that does not know the new one may ignore it, and an ignored
    limit is worse than a refused request.
    """
    host = (urlsplit(base_url).hostname or "").rstrip(".")
    if host == OPENAI_HOST or host.endswith("." + OPENAI_HOST):
        return "max_completion_tokens"
    return "max_tokens"


class OpenAICompatibleAdapter:
    provider_type = "openai_compatible"

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        max_response_bytes: int,
        max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES,
    ) -> None:
        self._client = client
        self._max_response_bytes = max_response_bytes
        self._max_event_bytes = max_event_bytes

    # --- request ---------------------------------------------------------

    def validate_capabilities(self, request: ChatRequest, deployment: Deployment) -> None:
        capabilities = deployment.capabilities
        if not capabilities.chat:
            raise UnsupportedFeatureError("chat completions on this model")
        if request.stream and not capabilities.streaming:
            raise UnsupportedFeatureError("streaming on this model")
        roles = {message.role for message in request.messages}
        if "system" in roles and not capabilities.system_messages:
            raise UnsupportedFeatureError("system messages on this model")
        if "developer" in roles and not capabilities.developer_role:
            raise UnsupportedFeatureError("the developer role on this model")

    def prepare_request(self, request: ChatRequest, deployment: Deployment) -> PreparedRequest:
        body: dict[str, Any] = {
            "model": deployment.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "stream": request.stream,
        }
        # Without a limit from the client, the one the attempt's reservation was computed
        # with: an answer must not cost more than was reserved for it (ADR 0051).
        limit = request.max_tokens or request.output_token_bound
        if limit is not None:
            body[_token_limit_field(deployment.base_url)] = limit
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.stream and deployment.capabilities.stream_usage:
            # Ask for usage so it can be metered, whether or not the client wants the chunk.
            body["stream_options"] = {"include_usage": True}

        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if request.stream else "application/json",
        }
        if deployment.api_key:
            headers["Authorization"] = f"Bearer {deployment.api_key}"
        return PreparedRequest(path=CHAT_COMPLETIONS_PATH, body=body, headers=headers)

    # --- verification ----------------------------------------------------

    async def probe(self, deployment: Deployment) -> ProbeOutcome:
        """List the server's models with the credential (no tokens are spent)."""
        headers = {"Accept": "application/json"}
        if deployment.api_key:
            headers["Authorization"] = f"Bearer {deployment.api_key}"
        return await probe_get(
            self._client,
            deployment.base_url.rstrip("/") + MODELS_PATH,
            headers=headers,
            limits=timeout_for(deployment, read_seconds=deployment.first_byte_timeout_seconds),
        )

    # --- non-streaming ---------------------------------------------------

    async def complete(self, prepared: PreparedRequest, deployment: Deployment) -> ProviderResponse:
        url = self._url(deployment, prepared)
        timeout = timeout_for(deployment, read_seconds=deployment.first_byte_timeout_seconds)
        try:
            async with self._client.stream(
                "POST", url, json=prepared.body, headers=prepared.headers, timeout=timeout
            ) as response:
                status_error(response)
                body = await read_capped(response, max_bytes=self._max_response_bytes)
                status = response.status_code
        except httpx2.HTTPError as exc:
            raise self.classify_error(exc) from exc

        payload = self._parse_completion(body)
        return ProviderResponse(
            payload=payload, usage=self.normalize_usage(payload), upstream_status=status
        )

    def _parse_completion(self, body: bytes) -> dict[str, Any]:
        invalid = ProviderError(
            ProviderErrorKind.INVALID_RESPONSE,
            detail="upstream body is not a valid chat completion",
            retryable=False,
        )
        try:
            payload = json.loads(body)
            ChatCompletionResponse.model_validate(payload)
        except (ValueError, ValidationError) as exc:
            raise invalid from exc
        if not isinstance(payload, dict):
            raise invalid
        return payload

    # --- streaming -------------------------------------------------------

    async def stream(
        self, prepared: PreparedRequest, deployment: Deployment
    ) -> AsyncIterator[StreamChunk]:
        url = self._url(deployment, prepared)
        timeout = timeout_for(deployment, read_seconds=deployment.stream_idle_timeout_seconds)
        started = False
        try:
            async with self._client.stream(
                "POST", url, json=prepared.body, headers=prepared.headers, timeout=timeout
            ) as response:
                status_error(response)
                content_type = response.headers.get("content-type", "").lower()
                if not content_type.startswith("text/event-stream"):
                    raise ProviderError(
                        ProviderErrorKind.INVALID_RESPONSE,
                        detail=f"expected text/event-stream, got {content_type!r}",
                        retryable=False,
                    )
                async for data in sse_data(response, max_event_bytes=self._max_event_bytes):
                    if data == "[DONE]":
                        return
                    chunk = self._parse_chunk(data, started=started)
                    started = True
                    yield chunk
        except httpx2.HTTPError as exc:
            error = self.classify_error(exc)
            if started:
                raise ProviderError(
                    ProviderErrorKind.INTERRUPTED, detail=error.detail, retryable=False
                ) from exc
            raise error from exc

        # The upstream closed the stream without sending [DONE].
        kind = ProviderErrorKind.INTERRUPTED if started else ProviderErrorKind.INVALID_RESPONSE
        raise ProviderError(kind, detail="stream ended without [DONE]", retryable=False)

    def _parse_chunk(self, data: str, *, started: bool) -> StreamChunk:
        try:
            payload = json.loads(data)
        except ValueError as exc:
            raise self._bad_chunk("event data is not JSON", started) from exc
        if not isinstance(payload, dict):
            raise self._bad_chunk("event data is not a JSON object", started)
        if "error" in payload:
            kind = ProviderErrorKind.INTERRUPTED if started else ProviderErrorKind.REJECTED
            raise ProviderError(kind, detail="upstream sent an error event", retryable=False)
        if not isinstance(payload.get("choices"), list):
            raise self._bad_chunk("chunk has no choices list", started)
        usage = self.normalize_usage(payload)
        return StreamChunk(
            payload=payload, usage=usage if usage.source is UsageSource.REPORTED else None
        )

    @staticmethod
    def _bad_chunk(detail: str, started: bool) -> ProviderError:
        kind = ProviderErrorKind.INTERRUPTED if started else ProviderErrorKind.INVALID_RESPONSE
        return ProviderError(kind, detail=detail, retryable=False)

    # --- shared ----------------------------------------------------------

    def normalize_usage(self, payload: Mapping[str, object]) -> Usage:
        usage = payload.get("usage")
        if isinstance(usage, Mapping):
            prompt = usage.get("prompt_tokens")
            completion = usage.get("completion_tokens")
            total = usage.get("total_tokens")
            if is_count(prompt) and is_count(completion) and is_count(total):
                return Usage(prompt, completion, total, UsageSource.REPORTED)
        return Usage.unavailable()

    def classify_error(self, error: Exception) -> ProviderError:
        return classify_transport_error(error)

    @staticmethod
    def _url(deployment: Deployment, prepared: PreparedRequest) -> str:
        return deployment.base_url.rstrip("/") + prepared.path
