# Environment variable reference

Everything has a default, so `docker compose up` works without a `.env`.
`.env.example` lists the variables Compose reads; copy it to `.env` to override
them. `.env` is git-ignored and must never be committed.

All defaults below are **development-only**. Do not reuse them in a shared or
hosted environment: see [Running outside development](#running-outside-development).

**Secrets from files.** The gateway, the control API (and its jobs) and the lab-worker
also read any setting from a file named after it, in lower case, in the directory
`SECRETS_DIR` names (`/run/secrets/database_url`, `/run/secrets/credential_private_keys`).
An environment variable wins over a file. This is how the staging stack passes secrets
without putting them in a container's environment ([ADR 0035](../adr/0035-secrets-from-files.md)).

## Read by Docker Compose (`.env`)

| Variable | Default | Purpose | Secret |
|---|---|---|---|
| `APP_ENV` | `development` | Passed to the gateway, control API, seed job and web. Development-only behaviour (the seed, the encryption placeholder, plain-HTTP cookies, open sign-up) runs only when this is `development` | no |
| `DEV_SEED_API_KEY` | `tx_test_dev_only_key_for_local_use_0000000000000000000` | The plaintext virtual key the seed job registers. A development placeholder | no (dev only) |
| `DEV_ADMIN_EMAIL`, `DEV_ADMIN_PASSWORD` | `admin@tenax.local`, `tenax-dev-only-admin-password` | The owner account the seed creates so you can sign in to the console. Placeholders | no (dev only) |
| `DEV_ENCRYPTION_KEY` | `tenax-dev-only-encryption-placeholder` | Both the control API and the gateway derive a credential keypair from it. Every service **refuses to start with it set** unless `APP_ENV=development` | no (dev only) |
| `INTERNAL_API_TOKEN` | `tenax-dev-only-internal-api-token-placeholder` | The bearer token the control API uses to ask the gateway to verify a provider account. At least 32 characters. Never sent to a browser | **yes** (outside dev) |
| `DEV_MOCK_PROVIDER_KEY`, `DEV_MOCK_PROVIDER_KEY_SECOND` | `dev-mock-provider-key-not-a-secret`, `dev-mock-provider-key-second-not-a-secret` | The two credentials the bundled mock upstream accepts. The seed seals the first into the database; the smoke test gives the second to a second organization. Never in the gateway's environment | no (dev only) |
| `UPSTREAM_ALLOWED_HOSTS` | `mock-llm,host.docker.internal` | The only hosts an organization's provider accounts may name. Passed to the gateway, control API and seed | no |
| `LAB_LIVE_ALLOWED_HOSTS` | `mock-llm` | The hosts Tenax Lab may call (live benchmarks, evaluation runs, the playground). Passed to the gateway. See [Lab](lab.md) | no |
| `LIVE_SHADOW_ALLOWED_HOSTS` | `mock-llm` | The hosts live shadow may call. Passed to the gateway. See [routing policies](routing-policies.md#live-shadow) | no |
| `TENAX_WEB_PORT` | `13000` | Host port for the web app (127.0.0.1 only) | no |
| `TENAX_GATEWAY_PORT` | `18080` | Host port for the gateway | no |
| `TENAX_CONTROL_API_PORT` | `18081` | Host port for the control API | no |
| `TENAX_MOCK_LLM_PORT` | `18090` | Host port for mock-llm | no |
| `TENAX_POSTGRES_PORT` | `15432` | Host port for Postgres | no |
| `TENAX_REDIS_PORT` | `16379` | Host port for Redis | no |
| `POSTGRES_USER` | `tenax` | Database user | no |
| `POSTGRES_PASSWORD` | `tenax-dev-only-password` | Database password; keep it URL-safe because it is placed in `DATABASE_URL` | **yes** |
| `POSTGRES_DB` | `tenax` | Database name | no |
| `GATEWAY_DATABASE_PASSWORD` | `tenax-dev-only-gateway-db-password` | The password of `tenax_gateway`, the gateway's own database role ([ADR 0032](../adr/0032-a-least-privilege-database-role-for-the-gateway.md)); the migrate job sets it. URL-safe | **yes** |
| `LOGIN_IP_MAX_ATTEMPTS`, `SIGNUP_IP_MAX_ATTEMPTS` | `200`, `200` | The development stack's per-address limits, raised so the smoke test's many sign-ins from one address pass. Unset outside development to get the defaults below | no |

## Read by the services

Compose sets the ones marked "set by Compose"; the rest take their defaults.

### Gateway

| Variable | Default | Accepted values | Purpose |
|---|---|---|---|
| `DATABASE_URL` | none (required) | `postgresql+psycopg://...` | Set by Compose, as the `tenax_gateway` role. Where virtual keys, each project's catalog, routing policies and evidence are read, and requests and decisions written. Contains the password: a **secret** |
| `DATABASE_POOL_SIZE` | `20` | 1 to 200 | Connections each gateway process keeps open. Cover the requests one process serves at once; past the pool and its overflow, a request waits for a connection ([ADR 0042](../adr/0042-measuring-and-reducing-gateway-overhead.md)) |
| `DATABASE_MAX_OVERFLOW` | `10` | 0 to 200 | Extra connections opened for a burst and closed again. Pool + overflow, times the gateway processes, must stay under PostgreSQL's `max_connections` |
| `DATABASE_PRE_PING` | `false` | `true`, `false` | Test each connection with a round trip before lending it out. Off: it cost about 4 ms a request, and a PostgreSQL restart is handled the same way without it (the pool is discarded on the first failure; requests meanwhile are refused, retryable) |
| `DATABASE_POOL_RECYCLE_SECONDS` | `1800` | 60 or more | Replace connections older than this, so none outlives a server-side idle limit |
| `CATALOG_CACHE_SECONDS` | `2` | 0 to 10 | How long each gateway process reuses a project's catalog (accounts, deployments, aliases, sealed credentials, rate cards) before reading it again. A change made in the console, such as disabling an account or replacing a credential, reaches every request within this time. `0` reads it on every request. Keys, policies, evidence and budgets are always read per request ([ADR 0043](../adr/0043-a-short-lived-catalog-cache.md)) |
| `INTERNAL_PORT` | none | a port number | A second listener for `/internal/v1/...` and `/metrics` ([ADR 0033](../adr/0033-a-private-listener-and-prometheus-metrics.md)). Set, those paths are answered as unknown on the public port. Compose sets `9090` and publishes only the public port |
| `SHUTDOWN_GRACE_SECONDS` | `20` | 0 < n <= 300 | On SIGTERM, how long requests in progress may finish before they are cancelled |
| `APP_ENV` | `production` | `development`, `staging`, `production` | Defaults to production so nothing development-only runs by accident |
| `CREDENTIAL_PRIVATE_KEYS` | none | JSON `{"<key id>": "<base64url 32-byte X25519 private key>"}` | The keys that open sealed provider credentials. Required outside development. A **secret**: give it to the gateway only. [Credentials](credentials.md) |
| `DEV_ENCRYPTION_KEY` | none | any string | Development placeholder; a startup error unless `APP_ENV=development` |
| `INTERNAL_API_TOKEN` | none | at least 32 characters | Mounts `/internal/v1/probe` (the control API verifies a provider account) and `/internal/v1/lab/snapshot` and `/lab/execute` (Tenax Lab). **Unset, the internal routes do not exist.** A **secret** |
| `UPSTREAM_ALLOWED_HOSTS` | empty | comma-separated host names | The only hosts the gateway may call. **Empty permits none**, so a missing value fails closed. Re-checked each time a deployment is used |
| `UPSTREAM_REQUIRE_HTTPS` | `false` | `true`, `false` | Require `https://` upstream URLs. Set in hosted environments so a credential is never sent in the clear |
| `UPSTREAM_CONNECT_TIMEOUT_SECONDS` | `3.0` | number > 0 | Default connect timeout per deployment |
| `UPSTREAM_FIRST_BYTE_TIMEOUT_SECONDS` | `12.0` | number > 0 | Default time to the first byte (or first stream chunk) |
| `UPSTREAM_STREAM_IDLE_TIMEOUT_SECONDS` | `30.0` | number > 0 | Default maximum gap between stream chunks |
| `REQUEST_DEADLINE_SECONDS` | `25.0` | number > 0 | Default overall deadline for a non-streaming request |
| `STREAM_MAX_SECONDS` | `120.0` | number > 0 | Longest a single stream may run |
| `ROUTING_STATE_TIMEOUT_SECONDS` | `2.0` | number > 0 | Budget for reading the catalog, policy and evidence per request. If it is exceeded the request is refused with a retryable 503: a governed request is never served ungoverned. Each of the request's records (opened, budget reserved, attempt written, closed) has the same budget, and a request waits out at most one of them (ADR 0044) |
| `DECISION_QUEUE_SIZE` | `1000` | integer >= 1 | Decisions, usage observations and key last-use times are written off the response path through this bounded queue. When full, new items are dropped and counted, never the request |
| `DECISION_FLUSH_SECONDS` | `5.0` | number > 0 | How long shutdown waits for queued records to be written |
| `EXPOSE_ROUTE_DETAILS` | `false` | `true`, `false` | Send `x-tenax-provider` and `x-tenax-model` naming the chosen deployment. Compose turns it on for development; leave it off where the upstream must not be revealed. Stands in for a per-project privacy setting that does not exist yet |
| `MAX_REQUEST_BODY_BYTES` | `1048576` | integer >= 1024 | Larger bodies are refused with 413 |
| `MAX_UPSTREAM_RESPONSE_BYTES` | `4194304` | integer >= 1024 | Larger upstream bodies are rejected, not buffered |
| `REDIS_URL` | none (required) | `redis://host:port/db` (or `rediss://`) | Set by Compose. Rate counters, concurrency leases and circuit breakers shared by every gateway instance ([ADR 0024](../adr/0024-coordination-in-redis.md)). While Redis cannot be reached, governed requests are refused with a retryable 503 and readiness fails. Holds no spend: budgets are in PostgreSQL. A URL with a password is a **secret** |
| `REDIS_TIMEOUT_SECONDS` | `0.5` | number > 0 | How long one coordination call may take before the request is refused (fail closed) |
| `DEPLOYMENT_DEFAULT_MAX_CONCURRENCY` | `64` | integer >= 1 | Calls in flight at once to a deployment that declares no ceiling of its own. Unknown is not unlimited (SPEC.md 6.1) |
| `CIRCUIT_WINDOW_SECONDS` | `60` | number > 0 | Length of the window in which a deployment's failures are counted |
| `CIRCUIT_MIN_SAMPLES` | `5` | integer >= 1 | Finished calls needed in a window before the circuit can open |
| `CIRCUIT_FAILURE_RATIO` | `0.5` | 0 < x <= 1 | Share of failures (timeouts, 5xx, 429, malformed or interrupted responses) that opens the circuit |
| `CIRCUIT_COOLDOWN_SECONDS` | `30` | number > 0 | How long an open circuit keeps the deployment out of routing before probe calls test it |
| `CIRCUIT_HALF_OPEN_PROBES` | `1` | integer >= 1 | Calls allowed at once to test a recovering deployment |
| `RETRY_BACKOFF_SECONDS` | `0.25` | number >= 0 | Wait before retrying the same deployment when the upstream sent no `Retry-After`; doubled each time, capped at 2 s, and never past the request's deadline |
| `RESERVATION_GRACE_SECONDS` | `60` | number > 0 | How long a budget reservation or concurrency lease outlives the longest request before it is reclaimed as abandoned |
| `RECONCILE_INTERVAL_SECONDS` | `30` | number > 0 | How often each instance settles expired budget reservations (charging their reserved amount as uncertain) |
| `LAB_LIVE_ALLOWED_HOSTS` | empty | comma-separated host names | The hosts Tenax Lab's calls may reach, intersected with `UPSTREAM_ALLOWED_HOSTS`. **Empty permits none**: live benchmarks, evaluation runs and the playground are then refused. Compose sets `mock-llm`. Adding a paid provider's host lets Lab runs be billed ([Lab](lab.md)) |
| `LIVE_SHADOW_ALLOWED_HOSTS` | empty | comma-separated host names | The hosts live shadow calls may reach, intersected with `UPSTREAM_ALLOWED_HOSTS`. **Empty permits none**, whatever an administrator approves. Compose sets `mock-llm`. Adding a host lets projects send copies of real requests there, and be billed for them ([routing policies](routing-policies.md#live-shadow)) |

A deployment's timeouts and deadline can be overridden for that deployment in the console or
API. The effective values must satisfy `connect < first byte <= request deadline`; a
deployment that does not is treated as unusable (and reported as disabled in the
explanation) instead of stopping the gateway.

**There is no catalog file and no provider credential in the environment.** The catalog
(provider accounts, deployments, aliases) lives in the database and is managed per
organization in the console ([ADR 0019](../adr/0019-catalog-in-the-database.md)); credentials
are stored sealed ([ADR 0017](../adr/0017-credential-vault.md)).

### Control API, `migrate` and `seed`

| Variable | Default | Accepted values | Purpose |
|---|---|---|---|
| `DATABASE_URL` | none (required) | SQLAlchemy URL, `postgresql+psycopg://...` | Set by Compose from the `POSTGRES_*` values. A **secret** |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | `2` | integer >= 1 | libpq connect timeout. Readiness additionally has a hard 2.5 s deadline |
| `APP_ENV` | `production` | `development`, `staging`, `production` | Defaults to production so nothing development-only runs by accident. The seed job refuses to run unless this is `development` |
| `CREDENTIAL_PUBLIC_KEYS` | none | JSON `{"<key id>": "<base64url 32-byte X25519 public key>"}` | The keys provider credentials are sealed to. The control API can seal and never open. Required outside development |
| `CREDENTIAL_ACTIVE_KEY_ID` | the only key | a key id from the map | Which key seals new credentials. Required when there are several |
| `DEV_ENCRYPTION_KEY` | none | any string | Development placeholder; a startup error unless `APP_ENV=development` |
| `GATEWAY_INTERNAL_URL` | none | `http://gateway:9090` | Where to reach the gateway to verify a provider account. Set by Compose. With this or `INTERNAL_API_TOKEN` unset, verifying returns 503 |
| `INTERNAL_API_TOKEN` | none | at least 32 characters | Authenticates this service to the gateway. A **secret** |
| `UPSTREAM_ALLOWED_HOSTS`, `UPSTREAM_REQUIRE_HTTPS` | empty, `false` | as for the gateway | A provider account's address is checked against them when it is saved. Keep them equal to the gateway's |
| `WEB_ORIGINS` | `http://127.0.0.1:13000,http://localhost:13000` | comma-separated origins | Browser origins allowed to make cookie-authenticated changes. A request with another `Origin` is refused. Set to the web app's public origin(s) |
| `SESSION_TTL_SECONDS` | `43200` | integer >= 60 | How long a sign-in lasts at most |
| `SESSION_IDLE_SECONDS` | `7200` | integer >= 60 | A session unused for this long ends ([ADR 0036](../adr/0036-account-security-without-an-e-mail-channel.md)) |
| `SIGNUP_ENABLED` | on in development, off elsewhere | `true`, `false` | Whether anyone may create an account |
| `SECURE_COOKIES` | on except in development | `true`, `false` | The `Secure` cookie attribute |
| `PASSWORD_MIN_LENGTH` | `12` | integer >= 8 | Shortest accepted password |
| `LOGIN_MAX_FAILURES`, `LOGIN_LOCK_SECONDS` | `10`, `900` | integers >= 1 | Consecutive failed sign-ins before an account is locked, and for how long |
| `LOGIN_IP_MAX_ATTEMPTS`, `LOGIN_IP_WINDOW_SECONDS` | `30`, `300` | integers >= 1 | Failed sign-ins from one address (an IPv6 /64) across all accounts, per window, before that address gets `429` |
| `SIGNUP_IP_MAX_ATTEMPTS`, `SIGNUP_IP_WINDOW_SECONDS` | `10`, `3600` | integers >= 1 | Sign-ups from one address per window |
| `TRUST_CLIENT_IP_HEADER` | `false` | `true`, `false` | Use the web server's `x-tenax-client-ip` as the client address. Set it only where the control API is reachable from the web server alone (Compose's private network); otherwise anyone could choose their address |
| `GATEWAY_DATABASE_PASSWORD` | none | at least 16 characters | Read by `python -m app.db_roles` (the migrate job): gives `tenax_gateway` this password and the right to log in. Unset, the role stays `NOLOGIN`. A **secret** |
| `RETENTION_TRACE_DAYS` | `90` | integer >= 35 | `python -m app.retention` deletes request metadata (requests, attempts, decisions, usage) older than this ([retention](retention.md)) |
| `RETENTION_SESSION_DAYS` | `30` | integer >= 1 | Ended sessions are deleted this long after they end |
| `RETENTION_AUDIT_DAYS` | none (kept) | integer >= 365 | Audit events older than this are deleted; unset keeps them for ever |
| `ARGON2_TIME_COST`, `ARGON2_MEMORY_KIB`, `ARGON2_PARALLELISM` | `3`, `65536`, `4` | integers | Password hashing cost. Tests lower it |
| `DEV_SEED_API_KEY`, `DEV_ADMIN_EMAIL`, `DEV_ADMIN_PASSWORD`, `DEV_MOCK_PROVIDER_KEY` | none | | Only the seed job reads them |
| `LAB_DATA_PUBLIC_KEYS` | none | JSON `{"<key id>": "<base64url 32-byte X25519 public key>"}` | The keys evaluation items are sealed to (control API and seed). Without them, or the development placeholder, creating an evaluation set returns 503 ([ADR 0031](../adr/0031-lab-evaluation-data.md)) |
| `LAB_DATA_ACTIVE_KEY_ID` | the only key | a key id from the map | Which key seals new items |

The control API holds public keys only and cannot open a credential or an evaluation item.
Request bodies are limited in size and unknown fields are rejected.

### `lab-worker`

The same image as the control API, running `python -m app.lab.worker`
([Lab](lab.md)). It reads `DATABASE_URL`, `APP_ENV`, `DEV_ENCRYPTION_KEY`,
`GATEWAY_INTERNAL_URL` and `INTERNAL_API_TOKEN` as the control API does, and:

| Variable | Default | Accepted values | Purpose |
|---|---|---|---|
| `LAB_DATA_PRIVATE_KEYS` | none | JSON `{"<key id>": "<base64url 32-byte X25519 private key>"}` | The keys that open evaluation items. A **secret**: give it to the worker only. Without it (or the development placeholder) evaluation runs fail with `LAB_DATA_KEYS_MISSING` |
| `LAB_POLL_SECONDS` | `1.0` | 0 < x <= 60 | How often the worker looks for a queued run when idle |
| `LAB_STALE_AFTER_SECONDS` | `120` | integer >= 10 | A running run whose heartbeat is older than this is failed with `WORKER_LOST` |
| `CANARY_CHECK_SECONDS` | `10` | 0 < x <= 60 | How often the worker checks the guardrails of running canaries. The gateway stops serving a candidate whose last check is 120 seconds old ([ADR 0047](../adr/0047-policy-canaries.md)) |
| `LAB_HEARTBEAT_FILE` | `/tmp/tenax-lab-worker.heartbeat` | a path | Touched on every loop and during a run; `--check` (the health check) reads its age |

### Web

Read when a request is handled, never baked into the build, never sent to the browser.

| Variable | Default | Purpose |
|---|---|---|
| `CONTROL_API_INTERNAL_URL` | `http://control-api:8081` | Set by Compose. Where the web **server** calls the control API for every page and change |
| `GATEWAY_INTERNAL_URL` | `http://gateway:8080` | Set by Compose. Where the web server reads gateway readiness |
| `PUBLIC_GATEWAY_BASE_URL` | `http://127.0.0.1:18080` | Set by Compose from `TENAX_GATEWAY_PORT`. Where applications reach the gateway; shown in the console's example request. Display only |
| `APP_ENV` | none | Set by Compose. The session cookie is `Secure` unless this is `development` |
| `TENAX_COOKIE_SECURE` | derived from `APP_ENV` | `true`/`false` overrides the `Secure` attribute of the web app's cookies |

### mock-llm

| Variable | Default | Purpose |
|---|---|---|
| `MOCK_ACCEPTED_API_KEYS` | empty | Comma-separated bearer keys the mock accepts; with none set it accepts any. Compose sets the two development keys. Requiring one is how the smoke test proves the gateway sends the credential it opened |

## Running outside development

The defaults are placeholders. Before a shared or hosted environment:

| Setting | Value |
|---|---|
| `APP_ENV` | `production` (or `staging`). The seed will not run |
| `DEV_ENCRYPTION_KEY` | **unset**. Setting it is a startup error |
| `CREDENTIAL_PUBLIC_KEYS` and `CREDENTIAL_ACTIVE_KEY_ID` (control API), `CREDENTIAL_PRIVATE_KEYS` (gateway) | A generated keypair ([credentials](credentials.md)). The private key goes to the gateway only |
| `INTERNAL_API_TOKEN` | A long random value shared by the control API, the gateway and the lab-worker only |
| `LAB_DATA_PUBLIC_KEYS` and `LAB_DATA_ACTIVE_KEY_ID` (control API), `LAB_DATA_PRIVATE_KEYS` (lab-worker) | A keypair of their own, generated like the credential one. The private key goes to the worker only |
| `LAB_LIVE_ALLOWED_HOSTS` | Only hosts whose calls you are willing to pay for from Lab; empty disables live Lab calls |
| `LIVE_SHADOW_ALLOWED_HOSTS` | Only hosts that may see a copy of application requests; empty disables live shadow |
| `UPSTREAM_ALLOWED_HOSTS` | Exactly the provider hosts you approve. Nothing else is reachable |
| `UPSTREAM_REQUIRE_HTTPS` | `true` |
| `WEB_ORIGINS` | The web app's public origin(s), exactly |
| `SIGNUP_ENABLED` | `false`, except while the first accounts are created |
| `SECURE_COOKIES` / `TENAX_COOKIE_SECURE` | Leave unset (on) and serve the web app over HTTPS |
| `EXPOSE_ROUTE_DETAILS` | `false` unless clients may learn which upstream served them |
| `REDIS_URL` | A Redis reachable only by the gateways, with a password (`redis://:<password>@host:6379/0`) or TLS (`rediss://`) |
| `POSTGRES_PASSWORD` / `DATABASE_URL` | Strong and secret; the control API's and the jobs' |
| `GATEWAY_DATABASE_PASSWORD` and the gateway's `DATABASE_URL` | A separate strong password; the gateway connects as `tenax_gateway` |
| `INTERNAL_PORT` | Set (Compose uses `9090`), and never published |
| `TRUST_CLIENT_IP_HEADER` | `true` only if the control API is reachable from the web server alone |
| `LOGIN_IP_MAX_ATTEMPTS`, `SIGNUP_IP_MAX_ATTEMPTS` | Unset (the defaults), not the development stack's 200 |
| Secrets | From files through `SECRETS_DIR`, not the environment |

TLS: put a TLS-terminating proxy in front and publish only the web app and the gateway
through it; keep the control API, the gateway's internal port, PostgreSQL and Redis on a
private network. `deploy/staging` does exactly this with Caddy
([ADR 0040](../adr/0040-a-production-like-staging-stack.md)).

## Not defined yet

SPEC.md section 17.2 lists `OTEL_EXPORTER_OTLP_ENDPOINT` and `PROMPT_LOGGING_ENABLED`.
Nothing reads them yet, so they are not defined. Each is added,
with its default and secrecy, by the phase that uses it. (Prompts are never logged: there is
no switch to turn that on.)
