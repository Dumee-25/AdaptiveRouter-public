# ADR 0012: How streaming responses are relayed

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 5.6 requires SSE without buffering, cancellation on disconnect,
fallback only before the first visible output, and an explicit outcome (never a
splice) when a stream fails part-way. It leaves the wire convention for an
in-stream error open ("document SSE error event conventions").

## Decision

- **Connect and read the first chunk before responding.** A failure up to that
  point is an ordinary JSON error with a real HTTP status (503, 504, 502). The
  same point is where Phase 4's pre-stream fallback attaches.
- **After the first chunk the status is committed.** A failure then ends the
  stream with a single event and no `[DONE]`:
  `data: {"error": {"code": "STREAM_INTERRUPTED", "message": ..., "request_id": ..., "retryable": false}}`.
  A client that sees the stream end without `[DONE]` knows it was truncated.
  This uses a `data:` line with a top-level `error` object rather than an
  `event: error` line because the official OpenAI SDKs raise on exactly that
  shape; the SDK check in the smoke test proves it.
- **Nothing from another model is ever appended.** There is no fallback after
  the first chunk.
- **No buffering, with backpressure.** Chunks are written as they arrive; the
  upstream is read only as fast as the client consumes.
- **Client disconnect closes the upstream** connection, inside a shielded
  cancel scope so cleanup finishes even though the task is being cancelled. The
  smoke test proves it by asking mock-llm whether it saw the disconnect.
- **Usage.** The gateway asks the upstream for a usage chunk when the
  deployment declares `stream_usage`, so it can be metered. The chunk is
  forwarded only if the client set `stream_options.include_usage`; a strict
  client never sees a chunk it did not ask for.
- **Limits.** `STREAM_MAX_SECONDS` (default 120) bounds a stream; the idle
  timeout between chunks is the deployment's `stream_idle_timeout_seconds`;
  events larger than 1 MiB are rejected rather than buffered.

## Consequences

- Cancellation is only as prompt as the upstream's own: closing the connection
  does not guarantee the provider stops generating or billing.
- A reverse proxy in front of the gateway must not buffer SSE; the response
  sends `X-Accel-Buffering: no` and `Cache-Control: no-cache`.
