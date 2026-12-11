"""The provider adapter contract (SPEC.md section 6.2), fully typed.

Everything an adapter accepts, returns or raises is a type defined here, so the
execution layer never sees a vendor-specific shape or exception. A new provider
means a new adapter that satisfies ``ProviderAdapter``; nothing above it changes.
"""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol
from uuid import UUID

Role = Literal["system", "developer", "user", "assistant"]


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What a deployment is verified to support. Anything not declared is False."""

    chat: bool = False
    streaming: bool = False
    # The server accepts stream_options.include_usage and then sends usage.
    stream_usage: bool = False
    system_messages: bool = False
    developer_role: bool = False


@dataclass(frozen=True, slots=True)
class Deployment:
    """A configured, callable upstream model endpoint."""

    alias: str
    provider_type: str
    base_url: str
    model: str
    capabilities: Capabilities
    connect_timeout_seconds: float
    first_byte_timeout_seconds: float
    stream_idle_timeout_seconds: float
    # Overall budget for a non-streaming request. connect < first byte <= this.
    request_deadline_seconds: float
    # The resolved credential, never shown in a repr or log line. It is filled in
    # for the one deployment a request is sent to, at the moment it is sent.
    api_key: str | None = field(default=None, repr=False)
    # Which catalog rows this is. The credential is stored sealed (never plaintext)
    # and opened per call with the gateway's private key; it is bound to
    # ``credential_context``, so it opens only for its own account.
    deployment_id: UUID | None = None
    org_id: UUID | None = None
    provider_account_id: UUID | None = None
    sealed_credential: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True, slots=True)
class ChatRequest:
    """A validated request, in the gateway's own terms (not a wire model)."""

    messages: tuple[Message, ...]
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stream: bool = False
    # The client asked for a final usage chunk (stream_options.include_usage).
    include_usage: bool = False
    # The output bound the attempt's budget reservation was computed with (SPEC.md
    # section 7.4). A protocol that requires max_tokens (Anthropic's) is sent this
    # when the client gave none, so the reservation really is an upper bound.
    output_token_bound: int | None = None


@dataclass(frozen=True, slots=True)
class PreparedRequest:
    """A provider-native HTTP request, ready to send."""

    path: str
    body: dict[str, Any]
    headers: dict[str, str] = field(repr=False)


class UsageSource(StrEnum):
    REPORTED = "reported"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class Usage:
    """Token usage. ``UNAVAILABLE`` means unknown, which is not the same as zero."""

    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    source: UsageSource

    @classmethod
    def unavailable(cls) -> "Usage":
        return cls(None, None, None, UsageSource.UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class ProviderResponse:
    """A non-streaming completion: the Chat Completions JSON exactly as returned."""

    payload: dict[str, Any]
    usage: Usage
    upstream_status: int


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """One ``chat.completion.chunk``, exactly as returned."""

    payload: dict[str, Any]
    # Set when this chunk carried a usage object.
    usage: Usage | None = None


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """The answer to "does this account's credential work, and can it be reached?".

    ``error_code`` is a fixed vocabulary (``UPSTREAM_UNREACHABLE``,
    ``UPSTREAM_TIMEOUT``, ``UPSTREAM_REJECTED_CREDENTIAL``, ...): never an
    upstream body, URL or credential.
    """

    ok: bool
    latency_ms: int | None = None
    error_code: str | None = None


class ProviderErrorKind(StrEnum):
    TIMEOUT = "timeout"  # no answer in time: connect, first byte, or deadline
    UNAVAILABLE = "unavailable"  # unreachable, 429 or 5xx
    REJECTED = "rejected"  # the upstream answered 4xx
    INVALID_RESPONSE = "invalid_response"  # 2xx, but not a valid completion
    INTERRUPTED = "interrupted"  # a stream that had started stopped early


class ProviderError(Exception):
    """A classified upstream failure.

    ``detail`` is for operators and logs only. It never contains request
    content, upstream response bodies or credentials, and is never sent to a client.

    ``may_have_used_tokens`` is False only when the upstream cannot have run the
    request (it answered with an error status, or was never connected to). Anything
    else may have been billed, and is metered as uncertain (SPEC.md section 14.1).
    """

    def __init__(
        self,
        kind: ProviderErrorKind,
        *,
        detail: str,
        retryable: bool,
        upstream_status: int | None = None,
        retry_after_seconds: float | None = None,
        may_have_used_tokens: bool = True,
    ) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.retryable = retryable
        self.upstream_status = upstream_status
        self.retry_after_seconds = retry_after_seconds
        self.may_have_used_tokens = may_have_used_tokens


class UnsupportedFeatureError(Exception):
    """The request needs something the deployment is not declared to support."""

    def __init__(self, feature: str) -> None:
        super().__init__(feature)
        self.feature = feature


class ProviderAdapter(Protocol):
    """Translate between the gateway's request model and one provider's API."""

    provider_type: str

    def validate_capabilities(self, request: ChatRequest, deployment: Deployment) -> None:
        """Raise ``UnsupportedFeatureError`` before anything is sent."""
        ...

    def prepare_request(self, request: ChatRequest, deployment: Deployment) -> PreparedRequest: ...

    async def complete(
        self, prepared: PreparedRequest, deployment: Deployment
    ) -> ProviderResponse: ...

    def stream(
        self, prepared: PreparedRequest, deployment: Deployment
    ) -> AsyncIterator[StreamChunk]:
        """Yield chunks until the provider's terminator.

        Raises ``ProviderError`` if the upstream fails or if the stream ends
        without its terminator; a stream that ends quietly is not a success.
        """
        ...

    async def probe(self, deployment: Deployment) -> ProbeOutcome:
        """Check reachability and the credential without spending tokens."""
        ...

    def normalize_usage(self, payload: Mapping[str, object]) -> Usage: ...

    def classify_error(self, error: Exception) -> ProviderError: ...
