# Tenax

Tenax is an AI model routing gateway. An application calls one OpenAI-style
endpoint with `model: "tenax/auto"`; the routing engine (AdaptiveRouter) picks
which model serves the request. It first drops models that break a hard rule
(capability, region, budget, health), then scores the rest on cost, speed and
reliability, and records why it chose, so the decision can be inspected later.

Tenax is **not** a warehouse, ERP or business-operations system. The full
specification is [`SPEC.md`](SPEC.md) (v2.1).

> **Status: Phase 1, the gateway hot path.** Authenticated, validated, streaming
> and non-streaming chat completions work end to end against a mock upstream and
> a real local model. There is **no routing yet**: every request goes to one
> configured deployment. See [Current limitations](#current-limitations).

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
key for local use. The key is a published placeholder:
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
may use. Two things worth knowing:

- **A stream that ends without `data: [DONE]` was cut short.** After the first
  chunk a failure ends the stream with a `STREAM_INTERRUPTED` error event, and
  nothing from another model is ever spliced in.
- **Unsupported parameters are rejected, not ignored** (`tools`,
  `response_format`, `n`, ...), so nothing is silently dropped.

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
| `smoke` | Bring the stack up and exercise it end to end: auth, the documented request, streaming, failures, a client disconnect, the official SDK (`--down` tears it down afterwards; `--local-llm` also calls a real local model) |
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
  gateway/               FastAPI data plane: auth, aliases, providers, execution
  control_api/           FastAPI control plane, SQLAlchemy, Alembic, dev seed
  mock_llm/              deterministic upstream with failure and stream fixtures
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

- **No routing.** `tenax/auto` and `tenax/<task-class>` go to one configured
  default deployment. There is no AdaptiveRouter, policy, cost or latency
  scoring, quality gate, observe mode, fallback, retry, budget or rate limit.
  Those are Phases 2 to 4.
- **One adapter, no cloud providers.** Only `openai_compatible` exists (Ollama,
  llama.cpp, vLLM and the mock). OpenAI and Anthropic adapters need BYOK
  credentials, which arrive with Connect (Phase 3) and Phase 4. No paid API is
  called anywhere in this repository.
- **No key management.** Keys are created by the development seed. There is no
  API or UI to issue, rotate or revoke them, and no multi-tenant isolation tests
  beyond the schema's constraints.
- **Nothing is persisted about requests.** There is an access log line per
  request (metadata only), but no stored traces, usage, cost or metrics.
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
