# ADR 0026: The Anthropic adapter: native Messages API behind the same contract

- Status: Accepted
- Date: 2026-12-11

## Context

The MVP needs a second native provider beside the OpenAI-compatible one (SPEC.md 4, 19
Phase 4). No real provider may be called in development or CI, and nothing above the
adapter may branch on provider type (AGENTS.md).

## Decision

`app/providers/anthropic.py` implements `ProviderAdapter` for Anthropic's Messages API
(`POST /v1/messages`, `x-api-key`, `anthropic-version: 2023-06-01`), and the mock
upstream gained the same endpoint so the whole path, credential included, is exercised
without a paid call. A provider account's `provider_type` (`openai_compatible` or
`anthropic`, a database CHECK since migration 0007) picks the adapter.

Mapping, request side:

- `system` messages are hoisted into the `system` field; the first remaining message
  must be from the user (Anthropic requires it), otherwise `UNSUPPORTED_FEATURE`.
  `developer` messages, `n > 1`, and anything outside the gateway's documented subset are
  refused, as everywhere.
- `temperature` above 1, or `temperature` together with `top_p`, cannot be expressed and
  are refused rather than clamped.
- Anthropic requires `max_tokens`. The adapter sends the request's own value, else the
  output-token bound the router reserved for the attempt, else `DEFAULT_MAX_TOKENS`
  (1024), so what is sent never exceeds what was reserved.

Response side: content blocks become one assistant message; `stop_reason` maps to
`finish_reason`; input, output and cache tokens become OpenAI-style `usage`. Streams are
translated event by event into Chat Completions chunks: the role chunk is held until the
first text, usage comes at `message_stop`, and a stream that ends without `message_stop`
is interrupted. An `error` event before any content (overloaded, api or rate-limit
errors) is a retryable failure that can fall back; after content it is
`STREAM_INTERRUPTED`. HTTP 529 (overloaded) is unavailable, like 503. Verification
probes `GET /v1/models`.

## Consequences

- Through Tenax, an Anthropic deployment speaks the same OpenAI-style API as every other,
  so a fallback from one provider to the other is invisible to the client (ADR 0023).
- The adapter is tested only against recorded-shape fixtures (`httpx2.MockTransport`)
  and the mock upstream; it has not been run against Anthropic's service, because no paid
  call is allowed without approval.
- Tools, images, JSON mode and extended thinking are not mapped; requests that use them
  are refused explicitly.
