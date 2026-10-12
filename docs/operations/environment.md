# Environment variable reference

Everything has a default, so `docker compose up` works without a `.env`.
`.env.example` lists the variables Compose reads; copy it to `.env` to override
them. `.env` is git-ignored and must never be committed.

All defaults below are **development-only**. Do not reuse them in a shared or
hosted environment.

## Read by Docker Compose (`.env`)

| Variable | Default | Purpose | Secret |
|---|---|---|---|
| `APP_ENV` | `development` | Passed to the seed job, which refuses to run unless this is `development` | no |
| `DEV_SEED_API_KEY` | `tx_test_dev_only_key_for_local_use_0000000000000000000` | The plaintext virtual key the seed job registers. A development placeholder | no (dev only) |
| `TENAX_WEB_PORT` | `13000` | Host port for the web app (127.0.0.1 only) | no |
| `TENAX_GATEWAY_PORT` | `18080` | Host port for the gateway | no |
| `TENAX_CONTROL_API_PORT` | `18081` | Host port for the control API | no |
| `TENAX_MOCK_LLM_PORT` | `18090` | Host port for mock-llm | no |
| `TENAX_POSTGRES_PORT` | `15432` | Host port for Postgres | no |
| `TENAX_REDIS_PORT` | `16379` | Host port for Redis | no |
| `POSTGRES_USER` | `tenax` | Database user | no |
| `POSTGRES_PASSWORD` | `tenax-dev-only-password` | Database password; keep it URL-safe because it is placed in `DATABASE_URL` | **yes** |
| `POSTGRES_DB` | `tenax` | Database name | no |

## Read by the services

Compose sets the ones marked "set by Compose"; the rest take their defaults.

### Gateway

| Variable | Default | Accepted values | Purpose |
|---|---|---|---|
| `DATABASE_URL` | none (required) | `postgresql+psycopg://...` | Set by Compose. Where virtual keys and routing policies are read, and routing decisions written. Contains the password: a **secret** |
| `DEPLOYMENTS_FILE` | `/etc/tenax/deployments.json` | path | Set by Compose (mounts `services/gateway/config/deployments.dev.json`). The deployment catalog |
| `UPSTREAM_ALLOWED_HOSTS` | empty | comma-separated host names | Set by Compose. The only hosts the gateway may call. **Empty permits none**, so a missing value fails closed |
| `UPSTREAM_REQUIRE_HTTPS` | `false` | `true`, `false` | Require `https://` upstream URLs. Set in hosted environments |
| `UPSTREAM_CONNECT_TIMEOUT_SECONDS` | `3.0` | number > 0 | Default connect timeout per deployment |
| `UPSTREAM_FIRST_BYTE_TIMEOUT_SECONDS` | `12.0` | number > 0 | Default time to the first byte (or first stream chunk) |
| `UPSTREAM_STREAM_IDLE_TIMEOUT_SECONDS` | `30.0` | number > 0 | Default maximum gap between stream chunks |
| `REQUEST_DEADLINE_SECONDS` | `25.0` | number > 0 | Default overall deadline for a non-streaming request |
| `STREAM_MAX_SECONDS` | `120.0` | number > 0 | Longest a single stream may run |
| `ROUTING_STATE_TIMEOUT_SECONDS` | `2.0` | number > 0 | Budget for reading the policy and evidence per request. If it is exceeded the request is refused with a retryable 503: a governed request is never served ungoverned |
| `DECISION_QUEUE_SIZE` | `1000` | integer >= 1 | Decisions and usage observations are written off the response path through this bounded queue. When full, new items are dropped and counted, never the request |
| `DECISION_FLUSH_SECONDS` | `5.0` | number > 0 | How long shutdown waits for queued records to be written |
| `EXPOSE_ROUTE_DETAILS` | `false` | `true`, `false` | Send `x-tenax-provider` and `x-tenax-model` naming the chosen deployment. Compose turns it on for development; leave it off where the upstream must not be revealed |
| `MAX_REQUEST_BODY_BYTES` | `1048576` | integer >= 1024 | Larger bodies are refused with 413 |
| `MAX_UPSTREAM_RESPONSE_BYTES` | `4194304` | integer >= 1024 | Larger upstream bodies are rejected, not buffered |

The three per-deployment timeouts and the deadline can be overridden for one
deployment in the catalog. The effective values must satisfy
`connect < first byte <= request deadline` or the gateway refuses to start.

**Catalog file.** `services/gateway/config/deployments.dev.json` lists each
deployment's alias, vendor (`provider`), upstream model, declared capabilities
and timeouts, plus what the router may assume: `region`, `capability_version`,
`context_window`, `max_output_tokens`, a `rate_card`, a `latency_prior` and a
`reliability_prior`. These are *declared*, each price and latency with a
`source` and a `verified` flag, and the explanation says which. A deployment with
no rate card or latency prior is never chosen by `tenax/auto`. A deployment's
credential is never in the file: `api_key_env` names an environment variable,
which is a **secret** and is read at startup. (`default_alias` from Phase 1 no
longer exists: the router chooses.)

### Control API, `migrate` and `seed`

| Variable | Default | Accepted values | Purpose |
|---|---|---|---|
| `DATABASE_URL` | none (required) | SQLAlchemy URL, `postgresql+psycopg://...` | Set by Compose from the `POSTGRES_*` values. A **secret** |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | `2` | integer >= 1 | libpq connect timeout. Readiness additionally has a hard 2.5 s deadline |
| `APP_ENV` | `production` | `development`, `staging`, `production` | Defaults to production so nothing development-only runs by accident. The seed job refuses to run unless this is `development` |
| `DEV_SEED_API_KEY` | none | a key matching `tx_<live\|test>_<32-128 chars>` | Only the seed job reads it |
| `DEPLOYMENTS_FILE` | none | path | Optional. The gateway's catalog, read by the seed job and `app.policy_cli` to check that a policy names deployments, providers and regions that exist. Compose mounts it for the seed job. If set but unreadable, they stop rather than skip the check |

### Web

| Variable | Default | Purpose |
|---|---|---|
| `GATEWAY_INTERNAL_URL` | `http://gateway:8080` | Set by Compose. Where the web **server** reads gateway readiness; read at request time, never exposed to the browser |
| `CONTROL_API_INTERNAL_URL` | `http://control-api:8081` | Set by Compose. Same, for the control API |

## Not defined yet

SPEC.md section 17.2 lists `REDIS_URL`, `DEV_ENCRYPTION_KEY`,
`OTEL_EXPORTER_OTLP_ENDPOINT`, `PROMPT_LOGGING_ENABLED` and
`PUBLIC_GATEWAY_BASE_URL`. Nothing reads them yet, so they are not defined. Each
is added, with its default and secrecy, by the phase that uses it. (Prompts are
never logged: there is no switch to turn that on.)
