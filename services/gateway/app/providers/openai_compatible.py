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
import time
from collections.abc import AsyncIterator, Mapping
from typing import Any, TypeGuard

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
from app.wire import ChatCompletionResponse

logger = logging.getLogger("tenax.gateway.providers.openai_compatible")

CHAT_COMPLETIONS_PATH = "/v1/chat/completions"
MODELS_PATH = "/v1/models"
DEFAULT_MAX_EVENT_BYTES = 1_048_576


def _is_count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # an HTTP-date; not worth parsing for a hint
    return seconds if seconds >= 0 else None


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
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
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
        """List the server's models with the credential.

        It costs no tokens (so it is safe against a metered provider), and it
        exercises the network path, TLS and authentication, which is what
        "verified" has to mean. Only the status is read: the body is neither
        needed nor trusted.
        """
        url = deployment.base_url.rstrip("/") + MODELS_PATH
        headers = {"Accept": "application/json"}
        if deployment.api_key:
            headers["Authorization"] = f"Bearer {deployment.api_key}"
        timeout = self._timeout(deployment, read_seconds=deployment.first_byte_timeout_seconds)
        started = time.monotonic()
        try:
            async with self._client.stream(
                "GET", url, headers=headers, timeout=timeout
            ) as response:
                status = response.status_code
        except httpx2.TimeoutException:
            return ProbeOutcome(ok=False, error_code="UPSTREAM_TIMEOUT")
        except httpx2.HTTPError:
            return ProbeOutcome(ok=False, error_code="UPSTREAM_UNREACHABLE")
        latency_ms = int((time.monotonic() - started) * 1000)

        if 200 <= status < 300:
            return ProbeOutcome(ok=True, latency_ms=latency_ms)
        if status in (401, 403):
            return ProbeOutcome(
                ok=False, latency_ms=latency_ms, error_code="UPSTREAM_REJECTED_CREDENTIAL"
            )
        if status in (404, 405, 501):  # reachable, but cannot be checked this way
            return ProbeOutcome(
                ok=False, latency_ms=latency_ms, error_code="UPSTREAM_PROBE_UNSUPPORTED"
            )
        if status == 408 or status == 429 or status >= 500:
            return ProbeOutcome(ok=False, latency_ms=latency_ms, error_code="UPSTREAM_UNAVAILABLE")
        return ProbeOutcome(ok=False, latency_ms=latency_ms, error_code="UPSTREAM_REJECTED")

    # --- non-streaming ---------------------------------------------------

    async def complete(self, prepared: PreparedRequest, deployment: Deployment) -> ProviderResponse:
        url = self._url(deployment, prepared)
        timeout = self._timeout(deployment, read_seconds=deployment.first_byte_timeout_seconds)
        try:
            async with self._client.stream(
                "POST", url, json=prepared.body, headers=prepared.headers, timeout=timeout
            ) as response:
                self._raise_for_status(response)
                body = await self._read_capped(response)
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

    async def _read_capped(self, response: httpx2.Response) -> bytes:
        parts: list[bytes] = []
        total = 0
        async for part in response.aiter_bytes():
            total += len(part)
            if total > self._max_response_bytes:
                raise ProviderError(
                    ProviderErrorKind.INVALID_RESPONSE,
                    detail=f"upstream response exceeded {self._max_response_bytes} bytes",
                    retryable=False,
                )
            parts.append(part)
        return b"".join(parts)

    # --- streaming -------------------------------------------------------

    async def stream(
        self, prepared: PreparedRequest, deployment: Deployment
    ) -> AsyncIterator[StreamChunk]:
        url = self._url(deployment, prepared)
        timeout = self._timeout(deployment, read_seconds=deployment.stream_idle_timeout_seconds)
        started = False
        try:
            async with self._client.stream(
                "POST", url, json=prepared.body, headers=prepared.headers, timeout=timeout
            ) as response:
                self._raise_for_status(response)
                content_type = response.headers.get("content-type", "").lower()
                if not content_type.startswith("text/event-stream"):
                    raise ProviderError(
                        ProviderErrorKind.INVALID_RESPONSE,
                        detail=f"expected text/event-stream, got {content_type!r}",
                        retryable=False,
                    )
                async for data in self._sse_data(response):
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

    async def _sse_data(self, response: httpx2.Response) -> AsyncIterator[str]:
        """The ``data`` payload of each server-sent event.

        Comment lines (``:``) and fields other than ``data`` are ignored. Memory
        is bounded: one event larger than the limit is rejected, not buffered.
        """
        buffer = bytearray()
        data_lines: list[str] = []
        pending_bytes = 0

        def feed(raw: bytes) -> str | None:
            nonlocal pending_bytes
            try:
                line = raw.rstrip(b"\r").decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ProviderError(
                    ProviderErrorKind.INVALID_RESPONSE,
                    detail="event is not valid UTF-8",
                    retryable=False,
                ) from exc
            if not line:
                if not data_lines:
                    return None
                event = "\n".join(data_lines)
                data_lines.clear()
                pending_bytes = 0
                return event
            if line.startswith(":"):
                return None
            field, _, value = line.partition(":")
            if field == "data":
                value = value.removeprefix(" ")
                pending_bytes += len(value)
                if pending_bytes > self._max_event_bytes:
                    raise ProviderError(
                        ProviderErrorKind.INVALID_RESPONSE,
                        detail=f"event exceeded {self._max_event_bytes} bytes",
                        retryable=False,
                    )
                data_lines.append(value)
            return None

        async for part in response.aiter_bytes():
            buffer += part
            while (newline := buffer.find(b"\n")) != -1:
                raw = bytes(buffer[:newline])
                del buffer[: newline + 1]
                event = feed(raw)
                if event is not None:
                    yield event
            if len(buffer) > self._max_event_bytes:
                raise ProviderError(
                    ProviderErrorKind.INVALID_RESPONSE,
                    detail=f"event exceeded {self._max_event_bytes} bytes",
                    retryable=False,
                )

        if buffer:
            feed(bytes(buffer))
        if data_lines:
            yield "\n".join(data_lines)

    # --- shared ----------------------------------------------------------

    def normalize_usage(self, payload: Mapping[str, object]) -> Usage:
        usage = payload.get("usage")
        if isinstance(usage, Mapping):
            prompt = usage.get("prompt_tokens")
            completion = usage.get("completion_tokens")
            total = usage.get("total_tokens")
            if _is_count(prompt) and _is_count(completion) and _is_count(total):
                return Usage(prompt, completion, total, UsageSource.REPORTED)
        return Usage.unavailable()

    def classify_error(self, error: Exception) -> ProviderError:
        if isinstance(error, ProviderError):
            return error
        if isinstance(error, httpx2.TimeoutException):
            return ProviderError(
                ProviderErrorKind.TIMEOUT, detail=type(error).__name__, retryable=True
            )
        if isinstance(error, httpx2.TransportError):
            return ProviderError(
                ProviderErrorKind.UNAVAILABLE, detail=type(error).__name__, retryable=True
            )
        return ProviderError(
            ProviderErrorKind.UNAVAILABLE, detail=type(error).__name__, retryable=False
        )

    def _raise_for_status(self, response: httpx2.Response) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        # Only the status is recorded: upstream bodies can echo request content.
        retry_after = _parse_retry_after(response.headers.get("retry-after"))
        if status == 408:
            kind, retryable = ProviderErrorKind.TIMEOUT, True
        elif status == 429 or status >= 500:
            kind, retryable = ProviderErrorKind.UNAVAILABLE, True
        else:
            kind, retryable = ProviderErrorKind.REJECTED, False
        raise ProviderError(
            kind,
            detail=f"upstream returned {status}",
            retryable=retryable,
            upstream_status=status,
            retry_after_seconds=retry_after,
        )

    @staticmethod
    def _url(deployment: Deployment, prepared: PreparedRequest) -> str:
        return deployment.base_url.rstrip("/") + prepared.path

    @staticmethod
    def _timeout(deployment: Deployment, *, read_seconds: float) -> httpx2.Timeout:
        connect = deployment.connect_timeout_seconds
        return httpx2.Timeout(connect=connect, read=read_seconds, write=connect, pool=connect)
