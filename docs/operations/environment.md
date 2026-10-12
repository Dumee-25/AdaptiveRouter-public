# Environment variable reference

Everything has a default, so `docker compose up` works without a `.env`.
`.env.example` lists the variables Compose reads; copy it to `.env` to override
them. `.env` is git-ignored and must never be committed.

All defaults below are **development-only**. Do not reuse them in a shared or
hosted environment.

## Read by Docker Compose (`.env`)

| Variable | Default | Purpose | Secret |
|---|---|---|---|
| `APP_ENV` | `development` | Passed to the gateway. The development pass-through is mounted only when this is `development` | no |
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
| `APP_ENV` | `development` | `development`, `staging`, `production` | Set by Compose. Outside `development` the pass-through is not mounted |
| `DEV_UPSTREAM_BASE_URL` | `http://mock-llm:8090` | http(s) URL | Set by Compose. The one upstream the development pass-through calls. Operator configuration; a request can never choose it |
| `DEV_UPSTREAM_MODEL` | `mock-llm-1` | string | Model id sent upstream in place of `tenax/auto` |
| `DEV_UPSTREAM_CONNECT_TIMEOUT_SECONDS` | `2.0` | number > 0 | Connect timeout for the upstream call |
| `DEV_UPSTREAM_TIMEOUT_SECONDS` | `30.0` | number > 0 | Read, write and pool-acquire timeout for the upstream call |

### Control API and `migrate`

| Variable | Default | Accepted values | Purpose |
|---|---|---|---|
| `DATABASE_URL` | none (required) | SQLAlchemy URL, `postgresql+psycopg://...` | Set by Compose from the `POSTGRES_*` values. Contains the password, so it is a **secret** |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | `2` | integer >= 1 | libpq connect timeout. Readiness additionally has a hard 2.5 s deadline |

### Web

| Variable | Default | Purpose |
|---|---|---|
| `GATEWAY_INTERNAL_URL` | `http://gateway:8080` | Set by Compose. Where the web **server** reads gateway readiness; read at request time, never exposed to the browser |
| `CONTROL_API_INTERNAL_URL` | `http://control-api:8081` | Set by Compose. Same, for the control API |

## Not defined yet

SPEC.md section 17.2 lists `REDIS_URL`, `DEV_ENCRYPTION_KEY`,
`OTEL_EXPORTER_OTLP_ENDPOINT`, `PROMPT_LOGGING_ENABLED`, `STREAM_MAX_SECONDS`
and `PUBLIC_GATEWAY_BASE_URL`. Nothing in Phase 0 reads them, so they are not
defined. Each is added, with its default and secrecy, by the phase that uses it.
