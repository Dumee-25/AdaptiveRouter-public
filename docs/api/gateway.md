# Gateway API (Phase 0)

> **Development only.** `POST /v1/chat/completions` in this build is a
> pass-through to one configured upstream (the bundled `mock-llm`). It has no
> authentication, routing, streaming or metering, and Phase 1 replaces it. See
> [ADR 0009](../adr/0009-gateway-dev-pass-through.md).

The machine-readable contract is
[`packages/schemas/openapi/gateway.openapi.json`](../../packages/schemas/openapi/gateway.openapi.json).
Locally the gateway listens on `http://127.0.0.1:18080`.

## `POST /v1/chat/completions`

The documented request is [`chat-completions.request.json`](chat-completions.request.json):

```json
{
  "model": "tenax/auto",
  "messages": [
    { "role": "system", "content": "Be concise." },
    { "role": "user", "content": "Say hello." }
  ],
  "max_tokens": 50,
  "stream": false
}
```

### Request fields

| Field | Type | Notes |
|---|---|---|
| `model` | string, required | Only `tenax/auto`. Anything else returns `UNKNOWN_MODEL_ALIAS` |
| `messages` | array, required, at least 1 | Each `{role, content}`; `role` is `system`, `developer`, `user` or `assistant`; `content` must be a string (text only) |
| `max_tokens` | integer >= 1, optional | Passed through |
| `temperature` | number 0 to 2, optional | Passed through |
| `top_p` | number 0 to 1, optional | Passed through |
| `stream` | boolean, optional | Must be `false` or omitted; `true` returns `UNSUPPORTED_FEATURE` |

Types are strict: `"temperature": "0.5"` is rejected, not coerced. **Any other
field is rejected with `UNSUPPORTED_FEATURE`, never silently dropped.** That
includes `tools`, `tool_choice`, `response_format`, `n` and `seed`. The
`x-tenax-task-class` and `x-tenax-policy` headers are rejected as well; they
need project configuration that does not exist yet.

### Response

`200` with the upstream's Chat Completions body, unchanged (extra fields kept),
and an `x-tenax-request-id` header:

```json
{
  "id": "chatcmpl-mock-0001",
  "object": "chat.completion",
  "created": 1767225600,
  "model": "mock-llm-1",
  "choices": [
    {
      "index": 0,
      "message": { "role": "assistant", "content": "This is a deterministic response from mock-llm." },
      "finish_reason": "stop"
    }
  ],
  "usage": { "prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20 }
}
```

### Errors

Every failure uses one envelope (SPEC.md section 5.8). `request_id` matches the
`x-tenax-request-id` response header.

```json
{
  "error": {
    "code": "INVALID_REQUEST",
    "message": "Invalid request. messages: Field required",
    "request_id": "req_3406d6ccd8aa4b1aa66857c464c5afe6",
    "retryable": false
  }
}
```

| Code | HTTP | Retryable | When |
|---|---|---|---|
| `INVALID_REQUEST` | 400 | no | Malformed JSON, missing or wrongly typed field |
| `UNSUPPORTED_FEATURE` | 400 | no | A field, header or value outside the supported subset, including `stream: true` |
| `UNKNOWN_MODEL_ALIAS` | 404 | no | `model` is not `tenax/auto` |
| `UPSTREAM_REJECTED` | 502 | no | The upstream returned a 4xx or a body that is not a valid chat completion |
| `UPSTREAM_UNAVAILABLE` | 503 | yes | The upstream could not be reached, or answered 429 or 5xx |
| `UPSTREAM_TIMEOUT` | 504 | yes | The upstream did not answer in time |
| `INTERNAL_ERROR` | 500 | no | An unexpected gateway error |

Error messages never contain request content, upstream error bodies, upstream
URLs or credentials.

## `GET /health/live` and `GET /health/ready`

`/health/live` returns `200 {"service": "gateway", "status": "ok"}` whenever the
process is running.

`/health/ready` returns `200` when the gateway can serve and `503` when it
cannot, with the named checks:

```json
{ "service": "gateway", "status": "ok", "checks": { "dev_upstream": "ok" } }
```

In this build "ready" means the development upstream answers its own readiness
probe. Responses never include URLs or configuration.
