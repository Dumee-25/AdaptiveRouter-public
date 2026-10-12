# Tenax

Tenax is an AI model routing gateway. An application calls one OpenAI-style
endpoint with `model: "tenax/auto"`; the routing engine (AdaptiveRouter) picks
which model serves the request. It first drops models that break a hard rule
(capability, region, budget, health), then scores the rest on cost, speed and
reliability, and records why it chose, so the decision can be inspected later.

Tenax is **not** a warehouse, ERP or business-operations system. The full
specification is [`SPEC.md`](SPEC.md) (v2.1).

> **Status: Phase 2, AdaptiveRouter v1.** `tenax/auto` and `tenax/<task-class>`
> are routed under a versioned policy: hard constraints first, then a strategy
> over what remains, with every decision stored with its explanation and margin.
> It runs against one seeded project, one attempt per request (failover is
> Phase 4). See [Routing](#routing) and [Current limitations](#current-limitations).

## Prerequisites

| Tool | Used for |
|---|---|
| Docker Desktop (Compose v2 or later), running | The stack and the smoke test |
| [uv](https://docs.astral.sh/uv/) | Python environments and the task runner |
| Node.js 24 and npm | The web app |
| Python 3.13 | Services (uv uses an installed 3.13 or fetches one) |
| git | |
| [Ollama](https://ollama.com/) with a local model (optional) | The real-model check and the `local` alias |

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
| gateway | http://127.0.0.1:18080 | `POST /v1/chat/completions`, `GET /v1/models` |
| control-api | http://127.0.0.1:18081 | Health endpoints |
| mock-llm | http://127.0.0.1:18090 | Deterministic upstream |
| postgres | 127.0.0.1:15432 | User, password and database `tenax` (see `.env.example`) |
| redis | 127.0.0.1:16379 | Running, not used yet |

The host ports are offset from the usual 3000/8080/5432 so they do not collide
with a local Postgres or dev server; override them in `.env`
(copy `.env.example`). Stop with `uv run scripts/tasks.py down`
(`--volumes` also deletes the database).

A one-shot `seed` job registers a synthetic organization, project and virtual
key for local use, publishes four routing policies and records synthetic
quality evidence. The key is a published placeholder:
`tx_test_dev_only_key_for_local_use_0000000000000000000`.

## Call the gateway

The body is [`docs/api/chat-completions.request.json`](docs/api/chat-completions.request.json).
In PowerShell use `curl.exe` (plain `curl` is an alias for `Invoke-WebRequest`):

```powershell
curl.exe -s http://127.0.0.1:18080/v1/chat/completions `
  -H "Authorization: Bearer tx_test_dev_only_key_for_local_use_0000000000000000000" `
  -H "Content-Type: application/json" `
  -d "@docs/api/chat-completions.request.json"
```

```bash
curl -s http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer tx_test_dev_only_key_for_local_use_0000000000000000000" \
  -H "Content-Type: application/json" \
  -d @docs/api/chat-completions.request.json
```

The response comes from `mock-llm`, through the gateway:

```json
{"id":"chatcmpl-mock-0001","object":"chat.completion","created":1767225600,"model":"mock-llm-1","choices":[{"index":0,"message":{"role":"assistant","content":"This is a deterministic response from mock-llm."},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}
```

With the official OpenAI SDK, only the base URL and key change:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:18080/v1",
    api_key="tx_test_dev_only_key_for_local_use_0000000000000000000",
)
stream = client.chat.completions.create(
    model="tenax/classify",  # the task class is carried in the model name
    messages=[{"role": "user", "content": "Say hello."}],
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

Aliases, streaming format, the error contract and every status code are in
[`docs/api/gateway.md`](docs/api/gateway.md). `GET /v1/models` lists what a key
may use. Three things worth knowing:

- **Nothing eligible is a `422 NO_ELIGIBLE_DEPLOYMENT`** that lists why each
  candidate was excluded, and nothing is sent upstream. Naming a deployment is
  still held to the policy's constraints.

- **A stream that ends without `data: [DONE]` was cut short.** After the first
  chunk a failure ends the stream with a `STREAM_INTERRUPTED` error event, and
  nothing from another model is ever spliced in.
- **Unsupported parameters are rejected, not ignored** (`tools`,
  `response_format`, `n`, ...), so nothing is silently dropped.

### Routing

The response above came from `mock-fast`, which the default policy
(`balanced-support`) chose among four deployments. The development stack names
the choice in `x-tenax-model`, the policy version in `x-tenax-policy-version`,
and stores the full explanation. Three workloads, three choices:

| Request | Chosen | Why |
|---|---|---|
| `tenax/classify`, a short ticket | `mock-fast` | The classify quality gate (95%) removes `local` (0.91) and `mock-economy` (its result is for an older evaluation set) |
| `tenax/summarize`, a long document | `mock-premium` | Only it has a context window the document fits in |
| `x-tenax-policy: cheapest` | `local` | Lowest estimated cost; the local model's rate is an admin-declared estimate |

Every price, latency and quality figure here is declared or synthetic, and the
explanation says so. How to operate policies, read decisions and use observe
mode: [`docs/operations/routing-policies.md`](docs/operations/routing-policies.md).
The engine: [`docs/architecture/adaptive-router.md`](docs/architecture/adaptive-router.md).

```bash
docker compose run --rm --no-deps control-api python -m app.policy_cli list
```

### A real local model

If Ollama is running on this machine, the `local` alias reaches it through the
gateway (`llama3.2:latest` by default; edit
`services/gateway/config/deployments.dev.json` for another). Nothing leaves the
machine. Do not point it at a `:cloud` model: those proxy to a third party.

```bash
curl -s http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer tx_test_dev_only_key_for_local_use_0000000000000000000" \
  -H "Content-Type: application/json" \
  -d '{"model":"local","messages":[{"role":"user","content":"Reply with one word: pong"}]}'
```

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
| `smoke` | Bring the stack up and exercise it end to end: auth, the documented request, streaming, failures, a client disconnect, routing (three workloads, a refusal, a policy change, observe mode, decision records read back from PostgreSQL), the official SDK (`--down` tears it down afterwards; `--local-llm` also calls a real local model) |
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
scripts/                 task runner, smoke test, SDK check
services/
  gateway/               FastAPI data plane: auth, aliases, routing, providers, execution
  control_api/           FastAPI control plane, SQLAlchemy, Alembic, policies, dev seed
  mock_llm/              deterministic upstream with failure and stream fixtures
apps/web/                Next.js control-plane shell
packages/
  adaptive_router/       the pure routing engine and policy schema
  schemas/               checked-in OpenAPI baselines
docs/                    architecture, ADRs, API and operations notes
```

## Documentation

- [`docs/architecture/overview.md`](docs/architecture/overview.md): data plane and control plane
- [`docs/adr/`](docs/adr/): why each significant decision was made
- [`docs/api/gateway.md`](docs/api/gateway.md): the gateway API as built
- [`docs/architecture/adaptive-router.md`](docs/architecture/adaptive-router.md): how a decision is made
- [`docs/operations/routing-policies.md`](docs/operations/routing-policies.md): policies, evidence, observe mode
- [`docs/operations/environment.md`](docs/operations/environment.md): environment variables

## Current limitations

- **One attempt, no failover.** The router already ranks the eligible backups,
  and policies carry the retry and fallback rules, but nothing acts on them
  before Phase 4: a deployment that fails fails the request. There are no
  budgets, rate limits or circuit breakers either.
- **Declared, not measured.** Prices, latency priors, reliability priors and the
  quality results are admin-declared or synthetic fixtures, labelled as such in
  every explanation. There is no live latency or error-rate estimate until
  Phase 4, and real quality evidence arrives with Tenax Lab (Phase 6).
- **One project.** Policies are operated with `app.policy_cli` against the
  database; there is no management API, role check or UI before Phase 3, so this
  must not be exposed to more than one tenant.
- **One adapter, no cloud providers.** Only `openai_compatible` exists (Ollama,
  llama.cpp, vLLM and the mock). OpenAI and Anthropic adapters need BYOK
  credentials, which arrive with Connect (Phase 3) and Phase 4. No paid API is
  called anywhere in this repository.
- **No key management.** Keys are created by the development seed. There is no
  API or UI to issue, rotate or revoke them, and no multi-tenant isolation tests
  beyond the schema's constraints.
- **Only routing is persisted about requests.** Each routed request stores its
  decision and explanation (never its content), and learned output lengths
  update a rolling average. There is no stored usage, cost, attempt trace or
  metrics until Phases 4 and 5.
- **`Idempotency-Key` and a client `x-tenax-request-id` are ignored.**
- **Text only.** No tools, `response_format`, images or other parameters outside
  the documented subset.
- **Development posture.** The gateway reads the database as the superuser, the
  Postgres password default is a placeholder, and TLS is not configured.
  Ports are loopback-only; do not publish them.
- **Redis runs but is not used**, and `worker` is not defined.
- **The real-model check is not in CI.** CI has no Ollama; `smoke --local-llm`
  is a local check.
- **ESLint 9 and TypeScript 5** are used because the current majors are not
  yet supported by `eslint-config-next` (ADR 0005). `npm audit` reports five
  high advisories in the web app's dev tooling, all one issue: `braces` up to
  3.0.3 (denial of service on pathological glob patterns), reached through
  `eslint-config-next`. It only runs on this repository's own files and is not
  in the runtime image; production dependencies audit clean.
