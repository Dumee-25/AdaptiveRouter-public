"""Adapter for Anthropic's native Messages API (SPEC.md section 6.3, item 3).

Text chat only, which is the subset this gateway accepts. Each supported field is
mapped explicitly, and anything that cannot be mapped without changing what the
request means is refused before it is sent (``UnsupportedFeatureError``):

- ``system`` (and, where declared, ``developer``) messages become the top-level
  ``system`` prompt. They must come before the conversation: a system message in
  the middle has no equivalent.
- The conversation must start with a ``user`` message.
- ``max_tokens`` is required by this API. Without one from the client, the
  output bound the attempt's budget reservation used is sent, so the reservation
  really is an upper bound (and, failing that, ``DEFAULT_MAX_TOKENS``).
- ``temperature`` above 1 has no equivalent (this API's range is 0 to 1), and
  ``temperature`` with ``top_p`` together is refused, as current models refuse it.

Responses and stream events are translated into the Chat Completions shapes the
gateway returns: ``chat.completion``, and ``chat.completion.chunk`` events. A
stream that stops without ``message_stop``, or sends an ``error`` event, is an
error, never a quiet success. Usage maps ``input_tokens`` (plus cache tokens, when
reported) to ``prompt_tokens`` and ``output_tokens`` to ``completion_tokens``.
"""

import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from typing import Any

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

logger = logging.getLogger("tenax.gateway.providers.anthropic")

MESSAGES_PATH = "/v1/messages"
MODELS_PATH = "/v1/models"
# The API version this adapter is written against, sent on every call.
API_VERSION = "2023-06-01"
# Anthropic's "overloaded" status, transient like a 503.
OVERLOADED_STATUS = 529
# Sent as max_tokens when neither the client nor the attempt's reservation set one.
# Routed attempts always carry the reservation's bound; this is a backstop.
DEFAULT_MAX_TOKENS = 1024

_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "refusal": "content_filter",
}
# Error event types that mean "try again later", as their HTTP equivalents do.
_TRANSIENT_ERROR_TYPES = frozenset({"overloaded_error", "api_error", "rate_limit_error"})
_PROMPT_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _finish_reason(stop_reason: object) -> str | None:
    if stop_reason is None:
        return None
    return _FINISH_REASONS.get(str(stop_reason), "stop")


def _prompt_tokens(usage: Mapping[str, object]) -> int | None:
    """Input tokens including any cache tokens: every one of them is billed input."""
    base = usage.get("input_tokens")
    if not is_count(base):
        return None
    total = base
    for key in _PROMPT_KEYS[1:]:
        value = usage.get(key)
        if is_count(value):
            total += value
    return total


class AnthropicAdapter:
    provider_type = "anthropic"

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

        conversation_started = False
        first_turn: str | None = None
        for message in request.messages:
            if message.role in ("system", "developer"):
                if conversation_started:
                    raise UnsupportedFeatureError(
                        "system messages after the conversation has started, on this model"
                    )
            else:
                conversation_started = True
                first_turn = first_turn or message.role
        if first_turn != "user":
            raise UnsupportedFeatureError(
                "a conversation that does not start with a user message, on this model"
            )
        if request.temperature is not None and request.temperature > 1:
            raise UnsupportedFeatureError("temperature above 1 on this model")
        if request.temperature is not None and request.top_p is not None:
            raise UnsupportedFeatureError("temperature and top_p together on this model")

    def prepare_request(self, request: ChatRequest, deployment: Deployment) -> PreparedRequest:
        system = [m.content for m in request.messages if m.role in ("system", "developer")]
        max_tokens = request.max_tokens or request.output_token_bound or DEFAULT_MAX_TOKENS
        body: dict[str, Any] = {
            "model": deployment.model,
            "messages": [
                {"role": m.role, "content": m.content}
                for m in request.messages
                if m.role in ("user", "assistant")
            ],
            "max_tokens": max_tokens,
            "stream": request.stream,
        }
        if system:
            body["system"] = "\n\n".join(system)
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p

        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if request.stream else "application/json",
            "anthropic-version": API_VERSION,
        }
        if deployment.api_key:
            headers["x-api-key"] = deployment.api_key
        return PreparedRequest(path=MESSAGES_PATH, body=body, headers=headers)

    # --- verification ----------------------------------------------------

    async def probe(self, deployment: Deployment) -> ProbeOutcome:
        """List the account's models with the credential (no tokens are spent)."""
        headers = {"Accept": "application/json", "anthropic-version": API_VERSION}
        if deployment.api_key:
            headers["x-api-key"] = deployment.api_key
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
                status_error(response, unavailable=frozenset({OVERLOADED_STATUS}))
                body = await read_capped(response, max_bytes=self._max_response_bytes)
                status = response.status_code
        except httpx2.HTTPError as exc:
            raise self.classify_error(exc) from exc

        payload = self._translate_message(body)
        return ProviderResponse(
            payload=payload, usage=self.normalize_usage(payload), upstream_status=status
        )

    def _translate_message(self, body: bytes) -> dict[str, Any]:
        invalid = ProviderError(
            ProviderErrorKind.INVALID_RESPONSE,
            detail="upstream body is not a valid message",
            retryable=False,
        )
        try:
            message = json.loads(body)
        except ValueError as exc:
            raise invalid from exc
        if not isinstance(message, dict) or message.get("type") != "message":
            raise invalid
        content = message.get("content")
        if not isinstance(content, list):
            raise invalid
        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                raise invalid  # only text is requested, so anything else is unexpected
            text = block.get("text")
            if not isinstance(text, str):
                raise invalid
            texts.append(text)
        usage = message.get("usage")
        prompt = _prompt_tokens(usage) if isinstance(usage, Mapping) else None
        completion = usage.get("output_tokens") if isinstance(usage, Mapping) else None

        payload: dict[str, Any] = {
            "id": str(message.get("id", "")),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": str(message.get("model", "")),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "".join(texts)},
                    "finish_reason": _finish_reason(message.get("stop_reason")),
                }
            ],
        }
        if prompt is not None and is_count(completion):
            payload["usage"] = {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            }
        try:
            ChatCompletionResponse.model_validate(payload)
        except ValidationError as exc:
            raise invalid from exc
        return payload

    # --- streaming -------------------------------------------------------

    async def stream(
        self, prepared: PreparedRequest, deployment: Deployment
    ) -> AsyncIterator[StreamChunk]:
        url = self._url(deployment, prepared)
        timeout = timeout_for(deployment, read_seconds=deployment.stream_idle_timeout_seconds)
        translator = _StreamTranslator()
        try:
            async with self._client.stream(
                "POST", url, json=prepared.body, headers=prepared.headers, timeout=timeout
            ) as response:
                status_error(response, unavailable=frozenset({OVERLOADED_STATUS}))
                content_type = response.headers.get("content-type", "").lower()
                if not content_type.startswith("text/event-stream"):
                    raise ProviderError(
                        ProviderErrorKind.INVALID_RESPONSE,
                        detail=f"expected text/event-stream, got {content_type!r}",
                        retryable=False,
                    )
                async for data in sse_data(response, max_event_bytes=self._max_event_bytes):
                    for chunk in translator.feed(data):
                        yield chunk
                    if translator.finished:
                        return
        except httpx2.HTTPError as exc:
            error = self.classify_error(exc)
            if translator.started:
                raise ProviderError(
                    ProviderErrorKind.INTERRUPTED, detail=error.detail, retryable=False
                ) from exc
            raise error from exc

        # The upstream closed the stream without message_stop.
        kind = ProviderErrorKind.INVALID_RESPONSE
        if translator.started:
            kind = ProviderErrorKind.INTERRUPTED
        raise ProviderError(kind, detail="stream ended without message_stop", retryable=False)

    # --- shared ----------------------------------------------------------

    def normalize_usage(self, payload: Mapping[str, object]) -> Usage:
        """Usage of a translated (Chat Completions shaped) payload."""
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


class _StreamTranslator:
    """Anthropic stream events in, ``chat.completion.chunk`` payloads out.

    Nothing is emitted for ``message_start``: the first chunk carries the role and
    the first text together, so an upstream that fails before producing any text
    fails before the client has been sent anything, and the request can still go
    elsewhere (SPEC.md section 8.2).
    """

    def __init__(self) -> None:
        self.started = False  # a chunk has been emitted
        self.finished = False  # message_stop arrived
        self._id = ""
        self._model = ""
        self._created = int(time.time())
        self._prompt_tokens: int | None = None
        self._completion_tokens: int | None = None
        self._stop_reason: object = None
        self._have_start = False

    def feed(self, data: str) -> list[StreamChunk]:
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise self._bad("event data is not JSON") from exc
        if not isinstance(event, dict):
            raise self._bad("event data is not a JSON object")
        kind = event.get("type")
        match kind:
            case "message_start":
                return self._on_start(event)
            case "content_block_delta":
                return self._on_delta(event)
            case "message_delta":
                return self._on_message_delta(event)
            case "message_stop":
                return self._on_stop()
            case "error":
                raise self._on_error(event)
            case "ping" | "content_block_start" | "content_block_stop":
                return []
            case _:
                return []  # an event type this version does not know: ignored, like ping

    def _on_start(self, event: Mapping[str, Any]) -> list[StreamChunk]:
        message = event.get("message")
        if not isinstance(message, dict):
            raise self._bad("message_start without a message")
        self._have_start = True
        self._id = str(message.get("id", ""))
        self._model = str(message.get("model", ""))
        usage = message.get("usage")
        if isinstance(usage, Mapping):
            self._prompt_tokens = _prompt_tokens(usage)
        return []

    def _on_delta(self, event: Mapping[str, Any]) -> list[StreamChunk]:
        if not self._have_start:
            raise self._bad("content before message_start")
        delta = event.get("delta")
        if not isinstance(delta, dict):
            raise self._bad("content_block_delta without a delta")
        if delta.get("type") != "text_delta":
            raise self._bad("a non-text delta")  # only text is requested
        text = delta.get("text")
        if not isinstance(text, str):
            raise self._bad("a text delta without text")
        content: dict[str, Any] = {"content": text}
        if not self.started:
            content = {"role": "assistant", "content": text}
        return [self._chunk(content, finish_reason=None)]

    def _on_message_delta(self, event: Mapping[str, Any]) -> list[StreamChunk]:
        delta = event.get("delta")
        if isinstance(delta, dict):
            self._stop_reason = delta.get("stop_reason")
        usage = event.get("usage")
        output = usage.get("output_tokens") if isinstance(usage, Mapping) else None
        if is_count(output):  # cumulative: the last one is the total
            self._completion_tokens = output
        return []

    def _on_stop(self) -> list[StreamChunk]:
        if not self._have_start:
            raise self._bad("message_stop before message_start")
        chunks: list[StreamChunk] = []
        delta: dict[str, Any] = {} if self.started else {"role": "assistant", "content": ""}
        chunks.append(self._chunk(delta, finish_reason=_finish_reason(self._stop_reason) or "stop"))
        if self._prompt_tokens is not None and self._completion_tokens is not None:
            usage = Usage(
                self._prompt_tokens,
                self._completion_tokens,
                self._prompt_tokens + self._completion_tokens,
                UsageSource.REPORTED,
            )
            payload = self._base()
            payload["choices"] = []
            payload["usage"] = {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
            }
            chunks.append(StreamChunk(payload=payload, usage=usage))
        self.finished = True
        return chunks

    def _on_error(self, event: Mapping[str, Any]) -> ProviderError:
        error = event.get("error")
        error_type = error.get("type") if isinstance(error, dict) else None
        if self.started:
            return ProviderError(
                ProviderErrorKind.INTERRUPTED,
                detail="upstream sent an error event",
                retryable=False,
            )
        if error_type in _TRANSIENT_ERROR_TYPES:
            return ProviderError(
                ProviderErrorKind.UNAVAILABLE,
                detail=f"upstream sent {error_type} before any content",
                retryable=True,
            )
        return ProviderError(
            ProviderErrorKind.REJECTED, detail="upstream sent an error event", retryable=False
        )

    def _base(self) -> dict[str, Any]:
        return {
            "id": self._id,
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": self._model,
        }

    def _chunk(self, delta: dict[str, Any], *, finish_reason: str | None) -> StreamChunk:
        payload = self._base()
        payload["choices"] = [{"index": 0, "delta": delta, "finish_reason": finish_reason}]
        self.started = True
        return StreamChunk(payload=payload)

    def _bad(self, detail: str) -> ProviderError:
        kind = ProviderErrorKind.INTERRUPTED if self.started else ProviderErrorKind.INVALID_RESPONSE
        return ProviderError(kind, detail=detail, retryable=False)
