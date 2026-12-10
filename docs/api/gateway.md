# Gateway API (Phase 3)

An OpenAI-compatible Chat Completions endpoint for a documented subset. This is
the contract as built; the machine-readable version is
[`packages/schemas/openapi/gateway.openapi.json`](../../packages/schemas/openapi/gateway.openapi.json).
Locally the gateway listens on `http://127.0.0.1:18080`.

> **What a key reaches.** A virtual key belongs to one project of one organization.
> Everything below (the model aliases, the task classes, the routing policy, the
> provider credentials used) is **that project's**, configured in the console or the
> [control API](control-api.md); another organization's models and credentials are
> not reachable by any request.
>
> **What routing means today.** `tenax/auto` and `tenax/<task-class>` are routed
> by AdaptiveRouter under the project's routing policy: hard constraints first,
> then the policy's strategy among what remains. There is **one attempt**: when
> the chosen deployment fails the request fails, because failover is Phase 4.
> See [Routing](#routing).

## Authentication

Every `/v1` request needs a virtual key:

```http
Authorization: Bearer tx_test_...
```

Keys are created in the console (*Connect > API keys*) or with
`POST /api/v1/projects/{id}/keys`, shown once, optionally given an expiry, rotated
(the old one keeps working for a chosen grace period) and revoked. A revoked or
expired key stops working on the next request. Missing, malformed, unknown,
revoked and expired keys all return the same `401 UNAUTHORIZED` (with
`WWW-Authenticate: Bearer`), so a response never confirms a key once existed. A key
that may not call inference, or one whose organization is suspended, gets
`403 FORBIDDEN`. The development seed registers the placeholder key in
[`.env.example`](../../.env.example). The client's key is never forwarded to an
upstream: the gateway authenticates to the provider with that organization's own
stored credential.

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
| `tenax/auto` | Let Tenax choose under the policy in force. Task class `general` unless the header sets one |
| `tenax/<task-class>` | Same, with the class in the name, e.g. `tenax/classify`. The class must be on the project's whitelist (`GET /v1/models` lists them) |
| an explicit alias | An alias mapped in the key's project (`GET /v1/models` lists them). Restricts the request to that alias' deployment. The policy's hard constraints still apply to it |

An unknown task class is `404 UNKNOWN_MODEL_ALIAS`; it never falls back to
`general` (ADR 0013).

### Headers

| Header | Behaviour |
|---|---|
| `x-tenax-task-class` | Optional; must be on the project's whitelist. Conflicting with a `tenax/<class>` model name is `400 INVALID_REQUEST` |
| `x-tenax-policy` | Optional; the name of one of the project's active policies. Without it the project's default policy applies. A name with no active version is `404 POLICY_NOT_FOUND`; a malformed one is `400 INVALID_REQUEST` |
| `Idempotency-Key` | Accepted and **ignored**: there is no replay protection yet |
| `x-tenax-request-id` (request) | Ignored. The gateway always generates its own |

### Response

`200` with the upstream's Chat Completions body, unchanged (extra fields are
kept), and these headers:

| Header | Value |
|---|---|
| `x-tenax-request-id` | `req_...`, the gateway's own id. Also on every error |
| `x-tenax-route-id` | `rt_...`, an opaque id for this routing decision |
| `x-tenax-policy-version` | `<policy name>@<version>`, the immutable version this request was routed under |
| `x-tenax-provider`, `x-tenax-model` | The chosen provider and deployment alias. **Sent only when the gateway is configured to** (`EXPOSE_ROUTE_DETAILS`; the development stack does), because naming the upstream is a privacy decision (SPEC.md section 5.5) |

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
| `UNKNOWN_MODEL_ALIAS` | 404 | no | `model` is not `tenax/auto`, a whitelisted `tenax/<class>`, or an alias mapped in the key's project. Another project's alias is indistinguishable from one that does not exist |
| `POLICY_NOT_FOUND` | 404 | no | `x-tenax-policy` names a policy with no active version, or the project has no default policy |
| `NO_ELIGIBLE_DEPLOYMENT` | 422 | no | The request is valid but no permitted deployment can serve it under the policy in force. The message lists why each candidate was excluded |
| `UPSTREAM_REJECTED` | 502 | no | The upstream returned a 4xx, or a body that is not a valid completion |
| `UPSTREAM_UNAVAILABLE` | 503 | yes | The upstream could not be reached, or answered 429 or 5xx (`Retry-After` passed on when given) |
| `UPSTREAM_TIMEOUT` | 504 | yes | The upstream did not answer within its first-byte timeout or the request deadline |
| `INTERNAL_ERROR` | 500 | no | An unexpected gateway error, a stored policy that cannot be read as a policy, or a provider credential that cannot be opened ("The provider credential could not be used": replace it in the console). Nothing is sent upstream |
| `INTERNAL_ERROR` | 503 | yes | Keys or routing state could not be read (the database is unreachable); the request fails closed |
| `STREAM_INTERRUPTED` | n/a | no | In-stream only: the stream failed after it began |

Messages never contain request content, upstream response bodies, upstream
addresses or credentials.

## Routing

For each request the gateway reads one snapshot: the policy in force (the
`x-tenax-policy` name, else the project's default) and the evidence it needs
(quality results, observed output lengths). The engine then:

1. takes the pool: the policy's `allowed_model_aliases`, or just the alias the
   client named;
2. removes every candidate that breaks a **hard constraint**, recording each
   reason: capabilities the request needs, provider and region allowlists,
   context window and `max_tokens`, unknown price, the per-request cost cap,
   predicted latency against the policy's timeouts and deadline, and the
   quality gate;
3. applies the policy's strategy (`fixed`, `priority`, `lowest_estimated_cost`,
   `lowest_predicted_latency` or `weighted`) to what is left, with a
   deterministic tie-break.

A hard constraint is never traded against a better score. The decision, with
every candidate's numbers and the margin to the runner-up, is stored (see
[`docs/operations/routing-policies.md`](../operations/routing-policies.md)); it
holds no request content. The policy's `deadline_ms` and timeouts also cap the
upstream call itself, and can only shorten a deployment's own timeouts.

When nothing is eligible the response is `422 NO_ELIGIBLE_DEPLOYMENT`, and
nothing is sent upstream:

```json
{
  "error": {
    "code": "NO_ELIGIBLE_DEPLOYMENT",
    "message": "No permitted deployment can serve this request under policy 'balanced-support' (version 1) for task class 'classify'. mock-economy: QUALITY_EVALUATION_STALE; mock-fast: MAX_TOKENS_EXCEEDS_LIMIT; ...",
    "request_id": "req_...",
    "retryable": false
  }
}
```

Naming a deployment (`model: "mock-fast"`) skips the choice but not the
governance: the same constraints are checked for that one alias, and a project
with no policy in force is refused. A capability the deployment lacks is still
reported as `UNSUPPORTED_FEATURE`, as before.

**Observe mode.** A project may name a *shadow policy*. For each routed request
the gateway also records what that policy would have chosen, from the same
snapshot, off the response path. It makes no upstream call and never changes the
served route; the difference is an **estimate**, not a measured saving.

## `GET /v1/models`

The aliases this key may use, in the OpenAI list shape, each with its declared
capabilities. `tenax/auto`, `tenax/general`, one `tenax/<class>` per whitelisted
class, and every alias of the key's project (including one whose deployment is not
usable right now: that is reported when it is requested). It does not reveal upstream
addresses or models.

The capabilities of the routed names (`tenax/auto`, `tenax/<class>`) are what
*some* routable deployment supports, because the router chooses per request. A
request that needs more than any one deployment offers is refused with
`NO_ELIGIBLE_DEPLOYMENT` rather than half-served.

## `GET /health/live` and `GET /health/ready`

`/health/live` returns `200` whenever the process is running. `/health/ready`
returns `200`, or `503` when the gateway cannot authenticate or route requests
(the database is unreachable, or not migrated to this version's schema):

```json
{ "service": "gateway", "status": "ok", "checks": { "database": "ok", "routing": "ok" } }
```

Readiness deliberately does **not** depend on provider health: an outage of one
upstream is handled per request, and taking the whole gateway out of rotation
for it would make the outage worse.

## Not part of this API

`/internal/v1/*` exists only when `INTERNAL_API_TOKEN` is set. It lets the control API ask
the gateway, the one service that can open a provider credential, to verify a provider
account, and it answers in a fixed vocabulary that never includes the provider's reply. It
is authenticated with that token, is not in the OpenAPI document and is not for
applications. It shares the gateway's port, so keep that port's `/internal` path off the
public network ([ADR 0020](../adr/0020-verification-and-multitenancy-in-the-gateway.md)).
