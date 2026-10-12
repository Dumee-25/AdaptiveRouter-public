# Tenax

Tenax is an AI model routing gateway. An application calls one OpenAI-style
endpoint with `model: "tenax/auto"`; the routing engine (AdaptiveRouter) picks
which model serves the request. It first drops models that break a hard rule
(capability, region, budget, health), then scores the rest on cost, speed and
reliability, and records why it chose, so the decision can be inspected later.

Tenax is **not** a warehouse, ERP or business-operations system. The full
specification is [`SPEC.md`](SPEC.md) (v2.1).

> **Status: Phase 0, the repository foundation.** The stack runs and the
> documented request returns correct JSON, but there is no authentication,
> routing, streaming or real provider yet. See [Current limitations](#current-limitations).

## Prerequisites

| Tool | Used for |
|---|---|
| Docker Desktop (Compose v2 or later), running | The stack and the smoke test |
| [uv](https://docs.astral.sh/uv/) | Python environments and the task runner |
| Node.js 24 and npm | The web app |
| Python 3.13 | Services (uv uses an installed 3.13 or fetches one) |
| git | |

`make` and `pnpm` are not needed.

## Start the stack

```bash
uv run scripts/tasks.py up
```

or, directly, `docker compose up --build`. All published ports are bound to
`127.0.0.1`:

| Service | URL | Notes |
|---|---|---|
| web | http://127.0.0.1:13000 | Live gateway and control API health |
| gateway | http://127.0.0.1:18080 | `POST /v1/chat/completions` (development only) |
| control-api | http://127.0.0.1:18081 | Health endpoints |
| mock-llm | http://127.0.0.1:18090 | Deterministic upstream |
| postgres | 127.0.0.1:15432 | User, password and database `tenax` (see `.env.example`) |
| redis | 127.0.0.1:16379 | Running, not used yet |

The host ports are offset from the usual 3000/8080/5432 so they do not collide
with a local Postgres or dev server; override them in `.env`
(copy `.env.example`). Stop with `uv run scripts/tasks.py down`
(`--volumes` also deletes the database).

## The documented request

The body is [`docs/api/chat-completions.request.json`](docs/api/chat-completions.request.json).
In PowerShell use `curl.exe` (plain `curl` is an alias for `Invoke-WebRequest`):

```powershell
curl.exe -s http://127.0.0.1:18080/v1/chat/completions -H "Content-Type: application/json" -d "@docs/api/chat-completions.request.json"
```

```bash
curl -s http://127.0.0.1:18080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d @docs/api/chat-completions.request.json
```

The response comes from `mock-llm`, through the gateway:

```json
{"id":"chatcmpl-mock-0001","object":"chat.completion","created":1767225600,"model":"mock-llm-1","choices":[{"index":0,"message":{"role":"assistant","content":"This is a deterministic response from mock-llm."},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}
```

Errors use one envelope, for example for a body with no `messages`:

```json
{"error":{"code":"INVALID_REQUEST","message":"Invalid request. messages: Field required","request_id":"req_...","retryable":false}}
```

Request fields, error codes and status mapping are in
[`docs/api/gateway.md`](docs/api/gateway.md).

> **`POST /v1/chat/completions` is a development-only pass-through.** It has no
> authentication, no routing and no streaming. It accepts only `model:
> "tenax/auto"`, forwards to one configured upstream, and is deleted by
> Phase 1, which builds the real hot path. It is mounted only when
> `APP_ENV=development`.

## Commands

Everything goes through one standard-library script, so the same commands work
in PowerShell, Git Bash and CI:

```bash
uv run scripts/tasks.py <task>
```

| Task | What it does |
|---|---|
| `install` | Install locked dependencies for every service and the web app |
| `up` | Build and start the Compose stack, wait until every health check passes |
| `down` | Stop the stack (`--volumes` deletes the database volume) |
| `migrate` | Apply Alembic migrations (starts Postgres if it is not running) |
| `smoke` | Bring the stack up, send the documented request, check the result (`--down` tears it down afterwards) |
| `lint` | ruff check and ESLint |
| `format` | ruff format and Prettier; `--check` changes nothing |
| `typecheck` | mypy (strict) and `tsc` |
| `test` | pytest and Vitest, including the OpenAPI drift tests |
| `openapi` | Regenerate the OpenAPI baselines; `--check` fails on drift |
| `check` | `lint`, `format --check`, `typecheck`, `test` and `openapi --check` |

Run `uv run scripts/tasks.py --help` for the list. CI
(`.github/workflows/ci.yml`) runs these same tasks, plus `smoke --down`.

### Migrations

Migrations are applied by the one-shot `migrate` Compose service on every
`up`, or on demand with `uv run scripts/tasks.py migrate`. The application
never creates tables itself, and the control API reports "not ready" until the
schema is at head.

### Changing an API

The OpenAPI documents in `packages/schemas/openapi/` are checked in and a test
fails if they drift from the code. After an intentional change, run
`uv run scripts/tasks.py openapi` and commit the regenerated files with it.

## Repository layout

```text
SPEC.md                  specification (source of truth)
AGENTS.md / CLAUDE.md    working rules for coding agents
docker-compose.yml       the local stack
scripts/                 task runner and smoke test
services/
  gateway/               FastAPI data plane (development pass-through for now)
  control_api/           FastAPI control plane, SQLAlchemy, Alembic
  mock_llm/              deterministic upstream
apps/web/                Next.js control-plane shell
packages/schemas/        checked-in OpenAPI baselines
docs/                    architecture, ADRs, API and operations notes
```

## Documentation

- [`docs/architecture/overview.md`](docs/architecture/overview.md): data plane and control plane
- [`docs/adr/`](docs/adr/): why each significant decision was made
- [`docs/api/gateway.md`](docs/api/gateway.md): the gateway API as built
- [`docs/operations/environment.md`](docs/operations/environment.md): environment variables

## Current limitations

This is a foundation, and it is deliberately incomplete:

- **No authentication.** Anyone who can reach the gateway port can call it.
  Ports are loopback-only; do not publish them.
- **No routing.** The gateway forwards every request to one configured
  upstream (`mock-llm`). There are no providers, policies, fallbacks, budgets,
  rate limits or quality gates.
- **Non-streaming, text-only.** `stream: true`, tools, `response_format` and
  every other parameter outside the documented subset are rejected.
- **Only `tenax/auto`.** Task-class aliases (`tenax/classify`, ...) come with
  Phase 1.
- **Nothing is recorded.** Request IDs are generated, but there are no
  traces, usage, cost or metrics yet, and no request body size limit.
- **The control API has no management endpoints** and the database holds only
  `alembic_version`. The product tables arrive with the phases that use them.
- **Redis runs but is not used.** `worker` and `local-llm` from SPEC.md section
  17.1 are not defined, because nothing in Phase 0 gives them work.
- **The web shell shows service health only.** There is no Insights, Lab or
  Connect, and no login.
- **ESLint 9 and TypeScript 5** are used because the current majors are not
  yet supported by `eslint-config-next` (ADR 0005). `npm audit` reports five
  high advisories in the web app's dev tooling, all one issue: `braces` up to
  3.0.3 (denial of service on pathological glob patterns), reached through
  `eslint-config-next`. It only runs on this repository's own files and is not
  in the runtime image; production dependencies audit clean. npm's only
  suggested fix is a downgrade to `eslint-config-next` 14.
- **Development credentials.** The Postgres password default is a placeholder
  for local use only.
