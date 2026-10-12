# ADR 0009: The Phase 0 gateway endpoint is a development-only pass-through

- Status: Superseded. The Phase 1 gateway replaced the pass-through; see ADRs 0010 to 0013.
- Date: 2026-10-12

## Context

Phase 0 needs `POST /v1/chat/completions` to return correct JSON from a real
upstream hop, but SPEC.md puts authentication, alias resolution, routing and
provider adapters in Phases 1 and 2. Shipping an unauthenticated forwarder that
looks like the product would be misleading.

## Decision

- The endpoint is a **development-only pass-through**
  (`app/api/v1/chat_completions.py`, `app/dev_upstream.py`). Every module,
  docstring, the OpenAPI description and the README say so. Phase 1 deletes it.
- It is only mounted when `APP_ENV=development`. The destination is operator
  configuration (`DEV_UPSTREAM_BASE_URL`); no request field can influence it
  (SPEC.md section 6.4).
- Only the alias **`tenax/auto`** is accepted, and it is mapped to the
  configured upstream model. Any other model returns `UNKNOWN_MODEL_ALIAS`
  rather than quietly serving a provider model name from the mock.
- The request model is strict and forbids unknown fields. Anything outside the
  documented subset (`tools`, `response_format`, `n`, `seed`, ...) and
  `stream: true` return `UNSUPPORTED_FEATURE`: rejected, not dropped
  (SPEC.md section 5.1). The `x-tenax-task-class` and `x-tenax-policy` headers
  are rejected too, because there is no project configuration to validate them
  against.
- Errors use the section 5.8 envelope with a gateway-generated `request_id`,
  also returned as `x-tenax-request-id`. Validation messages name fields and
  never echo request content. Upstream error bodies, URLs and credentials never
  reach the client.
- Status mapping: `INVALID_REQUEST` and `UNSUPPORTED_FEATURE` 400,
  `UNKNOWN_MODEL_ALIAS` 404, `UPSTREAM_REJECTED` (upstream 4xx or an invalid
  response) 502, `UPSTREAM_UNAVAILABLE` (connect error, upstream 429 or 5xx)
  503, `UPSTREAM_TIMEOUT` 504, `INTERNAL_ERROR` 500.
- `/health/ready` means the development upstream answers its own readiness
  probe. That is only true of this scaffold; the real gateway's readiness will
  be about its own dependencies, not provider health.

## Consequences

- The gateway returns exactly what the upstream sent (extra fields are kept),
  and the smoke test can tell the response came from mock-llm.
- Section 5.8 does not say which code a malformed upstream body should use, or
  which status `UNSUPPORTED_FEATURE` maps to. The choices above are recorded
  here for review.
