# Gateway API (Phase 1)

An OpenAI-compatible Chat Completions endpoint for a documented subset. This is
the contract as built; the machine-readable version is
[`packages/schemas/openapi/gateway.openapi.json`](../../packages/schemas/openapi/gateway.openapi.json).
Locally the gateway listens on `http://127.0.0.1:18080`.

> **What routing means today.** `tenax/auto` and `tenax/<task-class>` go to one
> configured default deployment. Choosing among deployments by cost, latency and
> reliability is the AdaptiveRouter, which arrives in Phase 2.

## Authentication

Every `/v1` request needs a virtual key:

```http
Authorization: Bearer tx_test_...
```

Missing, malformed, unknown, revoked and expired keys all return the same
`401 UNAUTHORIZED` (with `WWW-Authenticate: Bearer`), so a response never
confirms a key once existed. A key that may not call inference, or one whose
organization is suspended, gets `403 FORBIDDEN`. The development seed registers
the placeholder key in [`.env.example`](../../.env.example). The client's key is
never forwarded to an upstream.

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
| `model` | string, required | `tenax/auto`, `tenax/<task-class>`, or an alias from `GET /v1/models` |
| `messages` | array, required, at least 1 | Each `{role, content}`; `role` is `system`, `developer`, `user` or `assistant`; `content` must be a string (text only) |
| `max_tokens` | integer >= 1 | Passed through |
| `temperature` | number 0 to 2 | Passed through |
| `top_p` | number 0 to 1 | Passed through |
| `stream` | boolean | `true` returns server-sent events |
| `stream_options` | `{"include_usage": bool}` | Only with `stream: true`. `include_usage` adds a final usage chunk, provided the deployment reports usage (the `stream_usage` capability) |

Types are strict (`"temperature": "0.5"` is rejected, not coerced). **Any other
field is rejected with `UNSUPPORTED_FEATURE`, never silently dropped**: that
includes `tools`, `tool_choice`, `response_format`, `n`, `seed` and `stop`.
A deployment that is not declared to support streaming, system messages or the
developer role refuses a request that needs it before anything is sent upstream.

### Model aliases and task classes

| `model` | Meaning |
|---|---|
| `tenax/auto` | Let Tenax choose. Task class `general` unless the header sets one |
| `tenax/<task-class>` | Same, with the class in the name, e.g. `tenax/classify`. The class must be on the project's whitelist (`GET /v1/models` lists them) |
| an explicit alias | Restrict the request to that alias' deployment |

An unknown task class is `404 UNKNOWN_MODEL_ALIAS`; it never falls back to
`general` (ADR 0013).

### Headers

| Header | Behaviour |
|---|---|
| `x-tenax-task-class` | Optional; must be on the project's whitelist. Conflicting with a `tenax/<class>` model name is `400 INVALID_REQUEST` |
| `x-tenax-policy` | Rejected (`UNSUPPORTED_FEATURE`) until policies exist (Phase 2) |
| `Idempotency-Key` | Accepted and **ignored**: there is no replay protection yet |
| `x-tenax-request-id` (request) | Ignored. The gateway always generates its own |

### Response

`200` with the upstream's Chat Completions body, unchanged (extra fields are
kept), and the header `x-tenax-request-id: req_...`.

### Streaming (`stream: true`)

A `text/event-stream` of `chat.completion.chunk` events, then `data: [DONE]`:

```text
data: {"id":"...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hel"}}]}

data: {"id":"...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"lo"}}]}

data: [DONE]
```

- The gateway connects upstream and reads the first chunk **before** it
  responds, so a failure up to then is an ordinary JSON error with a real HTTP
  status (see the table below).
- After the first chunk the HTTP status is already 200. If the stream then
  fails, it ends with one error event and **no `[DONE]`**:

  ```text
  data: {"error":{"code":"STREAM_INTERRUPTED","message":"The stream was interrupted before it completed.","request_id":"req_...","retryable":false}}
  ```

  A stream that ends without `[DONE]` was truncated. The official OpenAI SDKs
  raise an `APIError` on this event. Nothing from another model is ever spliced
  into a stream.
- A usage-only chunk (`"choices": []`) is sent only when
  `stream_options.include_usage` is true.
- Streams are bounded by `STREAM_MAX_SECONDS` (default 120). If you put a proxy
  in front of the gateway, it must not buffer the response.

### Errors

One envelope everywhere. `request_id` matches the `x-tenax-request-id` header.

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
| `UNAUTHORIZED` | 401 | no | Missing, malformed, unknown, revoked or expired key |
| `FORBIDDEN` | 403 | no | The key may not call inference, or the organization is suspended |
| `INVALID_REQUEST` | 400 | no | Malformed JSON, a missing or wrongly typed field, a conflicting task class header |
| `INVALID_REQUEST` | 413 | no | The body is larger than `MAX_REQUEST_BODY_BYTES` |
| `INVALID_REQUEST` | 404 / 405 | no | No such endpoint, or the wrong method |
| `UNSUPPORTED_FEATURE` | 400 | no | A field, header or value outside the subset, or a capability the deployment lacks |
| `UNKNOWN_MODEL_ALIAS` | 404 | no | `model` is not `tenax/auto`, a whitelisted `tenax/<class>`, or a catalog alias |
| `UPSTREAM_REJECTED` | 502 | no | The upstream returned a 4xx, or a body that is not a valid completion |
| `UPSTREAM_UNAVAILABLE` | 503 | yes | The upstream could not be reached, or answered 429 or 5xx (`Retry-After` passed on when given) |
| `UPSTREAM_TIMEOUT` | 504 | yes | The upstream did not answer within its first-byte timeout or the request deadline |
| `INTERNAL_ERROR` | 500 | no | An unexpected gateway error |
| `INTERNAL_ERROR` | 503 | yes | Keys could not be checked (the database is unreachable); the request fails closed |
| `STREAM_INTERRUPTED` | n/a | no | In-stream only: the stream failed after it began |

Messages never contain request content, upstream response bodies, upstream
addresses or credentials.

## `GET /v1/models`

The aliases this key may use, in the OpenAI list shape, each with its declared
capabilities. `tenax/auto`, `tenax/general`, one `tenax/<class>` per whitelisted
class, and every catalog alias. It does not reveal upstream addresses or models.

## `GET /health/live` and `GET /health/ready`

`/health/live` returns `200` whenever the process is running. `/health/ready`
returns `200`, or `503` when the gateway cannot authenticate requests (the
database is unreachable or not migrated):

```json
{ "service": "gateway", "status": "ok", "checks": { "database": "ok" } }
```

Readiness deliberately does **not** depend on provider health: an outage of one
upstream is handled per request, and taking the whole gateway out of rotation
for it would make the outage worse.
