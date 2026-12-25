# Tenax

Tenax is an AI model routing gateway. An application calls one OpenAI-style
endpoint with `model: "tenax/auto"`; the routing engine (AdaptiveRouter) picks
which model serves the request. It first drops models that break a hard rule
(capability, region, budget, health), then scores the rest on cost, speed and
reliability, and records why it chose, so the decision can be inspected later.

Tenax is **not** a warehouse, ERP or business-operations system. The full
specification is [`SPEC.md`](SPEC.md) (v2.1).

> **Status: Phase 8, adaptive quality optimisation.** Organizations sign in to a
> console, bring their own provider credentials (stored sealed: only the gateway
> can open them), declare their models, map their project's aliases, publish
> versioned routing policies and issue API keys. The gateway routes each key's
> requests under its project's policy with that organization's own credentials,
> and no organization can reach another's. When a provider fails before the first
> byte it retries or falls back, across providers (an OpenAI-compatible and a native
> Anthropic adapter); circuit breakers, key rate limits and deployment concurrency hold
> across instances; project budgets are reserved atomically before any call; and every
> request and attempt is recorded with its cost. The console's Insights pages read those
> records back: traffic, latency and errors, cost by project and model (calculated cost and
> upper-bound cost kept apart), request history with each request's attempt waterfall and
> routing explanation, and the observe-mode comparison, every number computed from the
> stored rows. Tenax Lab compares routing policies against fixed, cheapest, fastest and
> priority baselines on versioned synthetic workloads (simulated from declared priors with a
> seed), on the project's recorded traffic (replayed), or through the gateway (live
> measured, only to hosts the operator allows), each report labelled, reproducible from its
> stored snapshot and exportable; and it runs labelled evaluation sets whose results decide
> which deployments a quality-gated policy admits. Phase 7 hardened it for a supervised
> pilot: the gateway on a least-privilege database role and a private port for its
> internal routes and Prometheus metrics, a decision recorded with every routed request,
> per-address sign-in limits, idle sessions and password change, retention, backups with a
> tested restore, security and load tests, dependency and secret scanning, and a
> production-like staging stack behind TLS. Phase 8 added changing a policy with evidence:
> quality evidence with sample sizes and intervals, paired policy comparisons on held-out
> cases, approved live shadow calls, and policy canaries that roll themselves back. What a pilot may rely on is written down in
> the [pilot operating envelope](docs/operations/pilot-envelope.md). See
> [The console](#the-console), [Routing](#routing),
> [Resilience and spend](#resilience-and-spend), [Insights](#insights), [Lab](#lab),
> [Changing a policy with evidence](#changing-a-policy-with-evidence),
> [Hardening and pilot readiness](#hardening-and-pilot-readiness) and
> [Current limitations](#current-limitations).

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
| web | http://127.0.0.1:13000 | The console (sign in at `/login`) and live gateway and control API health |
| gateway | http://127.0.0.1:18080 | `POST /v1/chat/completions`, `GET /v1/models` |
| control-api | http://127.0.0.1:18081 | The management API (`/api/v1`) and health endpoints |
| mock-llm | http://127.0.0.1:18090 | Deterministic upstream |
| postgres | 127.0.0.1:15432 | User, password and database `tenax` (see `.env.example`) |
| redis | 127.0.0.1:16379 | Key limits, concurrency and circuit breakers (no spend, no persistence) |

The host ports are offset from the usual 3000/8080/5432 so they do not collide
with a local Postgres or dev server; override them in `.env`
(copy `.env.example`). Stop with `uv run scripts/tasks.py down`
(`--volumes` also deletes the database).

A one-shot `seed` job (development only: it refuses to run otherwise) creates a
synthetic organization with an owner you can sign in as, a project, provider
accounts and deployments, a virtual key, four routing policies and synthetic
quality evidence. The key is a published placeholder:
`tx_test_dev_only_key_for_local_use_0000000000000000000`. The owner is
`admin@tenax.local` with the password `tenax-dev-only-admin-password`, also a
published placeholder (see `.env.example`).

## The console

Open http://127.0.0.1:13000/login and sign in as the seeded owner. The **Overview**
lists the steps for an organization and ticks each from what actually exists:

1. a **project** (the application boundary that owns keys, aliases and policies);
2. a **provider account**: an address the operator approved and, if it needs one, a
   credential. The credential is sealed when you save it and never shown again;
   the console immediately verifies it through the gateway;
3. a **deployment**: one model on that account, with what it can do, what it costs
   and how fast it is expected to be (declared, and labelled so);
4. a **model alias**: the name your application uses, mapped to deployments;
5. a **routing policy**, published and made the default (check it first);
6. an **API key**, shown once.

Then call the gateway with that key, exactly as below. To see the isolation, sign up
a second account at `/signup` (development only), create its organization and repeat
the steps with other names: the two never see each other's providers, credentials,
models, keys or policies, and each one's requests reach the provider with their own
credential. Roles (owner, admin, engineer, analyst, viewer) decide what each person is
offered, and the API enforces the same rules. Setting up an organization, day-two
operations and troubleshooting: [`docs/operations/connect.md`](docs/operations/connect.md).
Credentials and what to do if one leaks:
[`docs/operations/credentials.md`](docs/operations/credentials.md).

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

The same from TypeScript, with a stream and a structured error, is in
[`examples/typescript`](examples/typescript) (`npm ci`, then `npm start`).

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

### Resilience and spend

The seeded `failover` policy shows a fallback across providers: its first choice,
`mock-503`, always fails, the next, `mock-claude-overloaded`, is an Anthropic-style
deployment that answers 529, and the third, `mock-claude`, serves the request through the
gateway's native Anthropic adapter. The client sees one ordinary completion:

```bash
curl -s -D - http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer tx_test_dev_only_key_for_local_use_0000000000000000000" \
  -H "x-tenax-policy: failover" -H "Content-Type: application/json" \
  -d '{"model": "tenax/auto", "messages": [{"role": "user", "content": "Say hello."}]}'
```

`x-tenax-model: mock-claude` names what served it, and the three attempts are in
`upstream_attempts`. Retries and fallback happen only before the first byte; a stream
that has started is never continued by another model. Keys can carry requests-per-minute,
tokens-per-minute and concurrency limits, deployments a concurrency ceiling and a rate
cap, and projects daily and monthly budgets (console: **API keys**, **Deployments**,
**Budgets**). Operating them, and the Redis-outage and budget-reconciliation runbooks:
[`docs/operations/resilience-and-spend.md`](docs/operations/resilience-and-spend.md).

### Insights

After a few requests, the console's **Overview** leads with the last 24 hours. **Insights →
Traffic and latency** charts requests by outcome and p50/p95 duration per hour, with
reliability per deployment; **Spend → Usage and cost** breaks spend and tokens down by
project, deployment, provider, task class, key or day; **Insights → Decision Explorer**
lists every governed request and opens one as a trace: the attempt waterfall (for the
request above: `mock-503` failed, `mock-claude-overloaded` failed, `mock-claude`
succeeded), each attempt's usage and cost with its rate card, the budget hold, and the
routing decision with its candidates and margin. **Insights → Observe mode** compares
what each request's policy chose with what the shadow policy would have chosen. Spend charged at an upper bound
(no usage reported) is marked `≤` and called uncertain; observe-mode cost differences are
labelled estimates, not savings. Pages refresh themselves (pause with **Pause**), and every
chart has a table. Reading and checking the numbers:
[`docs/operations/insights.md`](docs/operations/insights.md).

### Lab

**Lab → Benchmarks** compares up to four policy versions and four baselines (cheapest,
fastest, priority, one fixed alias) on the same samples. A run is **simulated** (the
router's real decisions on the stored catalog snapshot, outcomes drawn from the declared
priors with a seed: nothing is called), **replayed** (the project's recorded requests of a
window decided again; measured where the choice matches what was served) or **live
measured** (calls through the gateway, metered and charged to the project's budgets, only to
deployments whose host is on `LAB_LIVE_ALLOWED_HOSTS`: the mock by default). The report
gives success rate, p50/p95 latency and time to first byte, fallback rate, cost (calculated
and upper bound apart), quality where measured, the range across repetitions, caveats, and
everything needed to repeat it; a rerun on the same snapshot and seed gives the same
digest; CSV and JSON exports carry the label on every row. **Lab → Evaluation sets** holds
labelled examples (sealed: never shown again) and runs them against deployments; the result
is what a policy's quality gate reads. Try it with the seeded synthetic `support-intents`
set and the `quality-gated` policy: before a run nothing is eligible, after one the cheaper
`mock-labeler-noisy` is refused with `QUALITY_GATE_FAILED` and `mock-labeler` serves.
**Lab → Playground** sends one prompt under a policy and shows the decision, cost and
answer once. Runs are executed by the `lab-worker` service, off the gateway's request path:
[`docs/operations/lab.md`](docs/operations/lab.md).

### Changing a policy with evidence

1. **Is it better?** A live benchmark on `intent-held-out` (80 labelled tickets that are in no
   evaluation set) compares each policy with the first, case by case: the difference in correct
   answers with its 95% interval, an exact test, the cases it broke and fixed, and any hard
   constraint it loosens. It also checks whether the pass rate behind a quality gate holds on
   those cases. Try `labels-cheapest` against `quality-gated`.
2. **What would it do to real requests?** **Insights → Observe mode** estimates it without a
   call. An administrator can also approve **live shadow**: for a sample of requests the gateway
   calls the shadow policy's choice after the caller has the answer, within a daily limit, to
   hosts on `LIVE_SHADOW_ALLOWED_HOSTS` (the mock by default). This costs money and shares the
   request with that model.
3. **Try it on a few.** A **canary** on the policy's page serves 1 to 50% of its requests under
   another published version. Guardrails on failures, latency and cost are checked every 10
   seconds and roll it back. A version that loosens a hard constraint cannot be a canary.
4. **Promote it**, or stop.

**Insights → Calibration** shows whether the router's predictions of reliability, latency and
cost match what happened. Details:
[`docs/operations/routing-policies.md`](docs/operations/routing-policies.md#changing-a-policy-with-evidence)
and [`docs/operations/lab.md`](docs/operations/lab.md#is-it-better).

### Hardening and pilot readiness

- **Staging.** `uv run scripts/tasks.py staging init` generates every secret into the
  git-ignored `deploy/staging/secrets/`; `staging up` starts the production shape behind
  Caddy on https://localhost:18443 (console) and https://localhost:18444 (gateway), with
  nothing else published, secrets as files and the gateway on its own database role;
  `staging check` verifies TLS, headers, grants, sign-in and a request end to end
  ([ADR 0040](docs/adr/0040-a-production-like-staging-stack.md)).
- **Operating.** [Onboarding](docs/operations/onboarding.md),
  [runbooks](docs/operations/runbooks.md) with alerts,
  [backups](docs/operations/backups.md) (`backup`, `restore-drill`),
  [retention](docs/operations/retention.md), the
  [release checklist](docs/operations/release-checklist.md) and the
  [threat model](docs/operations/threat-model.md).
- **People.** Tenax sends no e-mail, so an operator creates accounts and recovers them
  with `python -m app.admin_cli`; everyone can change their password on **Your account**
  ([ADR 0036](docs/adr/0036-account-security-without-an-e-mail-channel.md)).
- **Metrics.** The gateway serves Prometheus metrics on its internal port (`9090`, not
  published): `docker compose exec gateway python -c "import urllib.request;
  print(urllib.request.urlopen('http://127.0.0.1:9090/metrics').read().decode())"`.

### A real local model

If Ollama is running on this machine, the seeded `local` alias reaches it through
the gateway (`llama3.2:latest` by default; change the model under *Deployments >
local* in the console, or in `services/control_api/seed_data/catalog.json` before
seeding a fresh database). Nothing leaves the machine. Do not point it at a
`:cloud` model: those proxy to a third party.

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
| `smoke` | Bring the stack up and exercise it end to end: auth, the documented request, streaming, failures, a client disconnect, routing (three workloads, a refusal, a policy change, observe mode, decision records read back from PostgreSQL), credentials sent to the provider, then Phase 3: two people each set up an organization (sign-in, provider verified through the gateway, model, policy, key), routed calls use the right credential, nothing crosses between them, roles are enforced, secrets are stored sealed and never shown; then Phase 4: the native Anthropic adapter, fallback across providers before the first byte (streamed and not), every attempt recorded with its cost, a circuit opening, key rate and concurrency limits, budget settlement and refusal, concurrent requests against a budget in PostgreSQL, and a Redis outage failing closed; then Phase 5: every Insights view read back as each organization and role and compared with the same query in PostgreSQL (counts, spend split into calculated and upper bound, exact percentiles, the failover request's attempt waterfall, cost and decision, observe mode), no cross-tenant reads, and the console's Insights pages; then Phase 6: a simulated benchmark run by the Lab worker with its report compared with the stored rows (and each repetition), a rerun giving the same digest and another seed a different one, exports, a replay of the recorded traffic, Lab's role and cross-tenant refusals, an evaluation run whose stored result turns a quality-gated request from refused to served by the deployment that passed (read from the stored decision), a live benchmark and the playground metered as Lab's requests, no evaluation input or prompt anywhere in a dump of the database, and the console's Lab pages; the official SDK; then Phase 8: a canary's share and arms compared with the ledger, a promotion, an automatic rollback, live shadow refused without approval and then called, metered, compared and limited with no answer stored, a policy comparison recomputed from the stored rows, calibration against the ledger, and the console's pages for them; then Phase 7: the gateway's own database role and its grants, `/internal` and `/metrics` absent from the public port, the private listener's metrics, a decision for every routed request, and the TypeScript example (`--down` tears it down afterwards; `--local-llm` also calls a real local model). It reuses a running stack and its data: run `down --volumes` first for a clean run |
| `lint` | ruff check and ESLint |
| `format` | ruff format and Prettier; `--check` changes nothing |
| `typecheck` | mypy (strict) and `tsc` |
| `test` | pytest and Vitest, including the OpenAPI drift tests |
| `openapi` | Regenerate the OpenAPI baselines; `--check` fails on drift |
| `check` | `lint`, `format --check`, `typecheck`, `test` and `openapi --check` |
| `scan` | pip-audit of every locked Python project, `npm audit`, and gitleaks over the committed tree (`--no-secrets` skips gitleaks, which needs Docker) |
| `load` | Load and failure tests against the running stack (`--failures`, `--duration`, `--concurrency`, `--out`); [load tests](docs/operations/load-tests.md) |
| `backup` | `pg_dump` of the database into `backups/` (`--staging` for the staging stack) |
| `restore-drill` | Restore a backup into a throwaway database and check it matches (`--file`, `--staging`) |
| `staging` | `init`, `up`, `check`, `retention`, `down` for the production-like stack in `deploy/staging` |

Run `uv run scripts/tasks.py --help` for the list. CI
(`.github/workflows/ci.yml`) runs these same tasks, plus `scan` and `smoke --down`.

`smoke` starts the stack if it is not running and **reuses it, with its data, if it is**;
each run sets up a second organization under a random name. Run
`uv run scripts/tasks.py down --volumes` first for a clean slate. `--local-llm` needs
Ollama running on the host.

### Migrations

Migrations are applied by the one-shot `migrate` Compose service on every
`up`, or on demand with `uv run scripts/tasks.py migrate`. The application
never creates tables itself, and the control API reports "not ready" until the
schema is at head.

### Changing an API

The OpenAPI documents in `packages/schemas/openapi/` are checked in and a test
fails if they drift from the code. After an intentional change, run
`uv run scripts/tasks.py openapi` and commit the regenerated files with it. That
command also regenerates the console's TypeScript types from the control API's
document, and a web test fails if the two drift.

## Repository layout

```text
SPEC.md                  specification (source of truth)
AGENTS.md / CLAUDE.md    working rules for coding agents
docker-compose.yml       the local stack
deploy/staging/          the production-like stack: Compose file and Caddyfile (secrets git-ignored)
examples/typescript/     calling the gateway from TypeScript with the OpenAI SDK
scripts/                 task runner, smoke test, SDK check, staging, backup, load
services/
  gateway/               FastAPI data plane: auth, aliases, routing, providers, execution
  control_api/           FastAPI control plane: sign-in and roles, Connect, policies,
                         keys, budgets, audit, Insights, Lab and its worker; SQLAlchemy,
                         Alembic, dev seed
  mock_llm/              deterministic upstream with failure and stream fixtures
apps/web/                Next.js console (server-rendered; the browser never calls a backend)
packages/
  adaptive_router/       the pure routing engine and policy schema
  tenax_security/        shared by gateway and control API: egress rules, virtual keys,
                         the credential vault, Lab data sealing
  schemas/               checked-in OpenAPI baselines
docs/                    architecture, ADRs, API and operations notes
```

## Documentation

- [`docs/architecture/overview.md`](docs/architecture/overview.md): data plane and control plane
- [`docs/adr/`](docs/adr/): why each significant decision was made
- [`docs/api/gateway.md`](docs/api/gateway.md): the gateway API as built
- [`docs/api/control-api.md`](docs/api/control-api.md): the management API: sign-in, roles, every endpoint
- [`docs/architecture/adaptive-router.md`](docs/architecture/adaptive-router.md): how a decision is made
- [`docs/operations/connect.md`](docs/operations/connect.md): setting up an organization, day-two operations, troubleshooting
- [`docs/operations/credentials.md`](docs/operations/credentials.md): how provider credentials are protected, key setup and rotation, incidents
- [`docs/operations/routing-policies.md`](docs/operations/routing-policies.md): policies, evidence, observe mode
- [`docs/operations/resilience-and-spend.md`](docs/operations/resilience-and-spend.md): retries, fallback, limits, budgets, circuit breakers, runbooks
- [`docs/operations/insights.md`](docs/operations/insights.md): reading traffic, cost and traces; alerts; checking a number in SQL
- [`docs/operations/lab.md`](docs/operations/lab.md): benchmarks and their labels, live spend, evaluation sets and quality gates, the worker
- [`docs/operations/environment.md`](docs/operations/environment.md): environment variables, and what to change outside development
- [`docs/operations/pilot-envelope.md`](docs/operations/pilot-envelope.md): what a pilot is supported for, and what it is not
- [`docs/operations/onboarding.md`](docs/operations/onboarding.md): from nothing to an organization's first routed request
- [`docs/operations/runbooks.md`](docs/operations/runbooks.md): outages, leaks, accounts, rollback, deletion, alerts
- [`docs/operations/threat-model.md`](docs/operations/threat-model.md): threats, controls, tests, and the SPEC.md 13.5 checks
- [`docs/operations/backups.md`](docs/operations/backups.md), [`retention.md`](docs/operations/retention.md), [`load-tests.md`](docs/operations/load-tests.md), [`release-checklist.md`](docs/operations/release-checklist.md)
- [`CHANGELOG.md`](CHANGELOG.md): what changed, and what operators must do

## Current limitations

- **The pilot is supported up to 20 requests a second per gateway process.** On the
  development machine, against the mock model, one process kept the overhead hypothesis
  (p95 <= 75 ms, SPEC.md 16.3) at every rate tried, up to 40 a second, and served 105 to 127
  a second at saturation ([load tests](docs/operations/load-tests.md#results),
  [pilot envelope](docs/operations/pilot-envelope.md#how-much)). At saturation the overhead
  is over the target, and some off-path telemetry is dropped.
- **A catalog change takes up to 2 seconds to reach the gateway** (ADR 0043): disabling a
  provider account, replacing a credential or re-pointing an alias. Revoking a key or
  rolling back a policy still applies on the next request.
- **Fallback is before the first byte only, and only for routed names.** That is by
  design (SPEC.md 8.2): a stream is never continued by another model, and a request
  that names an alias is only served by it. Budgets are per project (no organization-
  or key-level budgets), alerts are shown in the console but not sent, and there is no
  queue: a full deployment is skipped, not waited for.
- **Declared, not measured.** Prices, capabilities, latency priors, reliability
  priors and the quality results are admin-declared or synthetic fixtures, labelled
  as such in every explanation. Verifying a provider proves the credential is
  accepted, not that a model does what was declared. There is no live latency or
  error-rate estimate: attempts are recorded from Phase 4, but the router's priors are
  not learned from them (**Insights → Calibration** shows where one is off, and a person
  corrects it; ADR 0050). Lab measures quality on labelled evaluation sets, but the
  seeded set and the two labelers that pass and fail it are synthetic stand-ins: no real
  model has been evaluated here, and a simulated benchmark is only as good as the priors.
- **Improvement is shown on synthetic data only.** The Phase 8 comparison finds
  `quality-gated` better than `labels-cheapest` on held-out tickets, but both labelers are
  keyword rules in the mock. It shows that the method works, not that any model or policy is
  good. It also finds that the seeded evaluation set overstates its labeler (24 of 24 there,
  57.5% on held-out cases).
- **Live traffic has no labels.** Canaries and live shadow compare failures, latency, cost and
  whether two answers were the same text. They cannot see a worse answer. There is no feedback
  endpoint.
- **Two adapters, tested against mocks.** `openai_compatible` (OpenAI-compatible
  servers, Ollama, llama.cpp, vLLM and the mock) and `anthropic` (the Messages API).
  The Anthropic adapter has been run only against fixtures and the mock upstream's
  Anthropic-style endpoint, never against Anthropic, because no paid API is called
  anywhere in this repository. Providers that need request signing (for example
  cloud-hosted model platforms) have no adapter. Verifying an account needs the server
  to list its models at `/v1/models`.
- **The keys that open credentials are files.** Provider credentials are stored sealed
  and only the gateway can open them, but its private key is a secret file on its host:
  there is no KMS or HSM (ADR 0038), and changing the keypair means replacing the
  credentials sealed to the old one
  ([`docs/operations/credentials.md`](docs/operations/credentials.md)).
- **Access is e-mail and password, without e-mail.** There are no invitation links,
  self-service password reset, e-mail verification, SSO or MFA; an operator creates and
  recovers accounts with `app.admin_cli` (ADR 0036). Policy drafts are not stored on the
  server: a document is validated, then published as an inactive version (ADR 0041).
- **Insights shows governed requests only, read live.** A request refused before routing
  (a bad key, a malformed body, a key's own limit) has no record, so it is in the gateway's
  log but not in Insights. Views are computed from the rows on every read (no rollups),
  which is exact and fast at pilot volume; a 31-day window of heavy traffic reads every
  request in it. Alerts are shown, not sent, and there are no exports. The gateway's
  Prometheus metrics count everything, refused requests included (ADR 0033).
- **Lab is deterministic scoring only, run by hand.** Exact match, field match and schema
  validity (SPEC.md 15.3); no rubric, human or LLM-judged scoring, no scheduled runs, and no
  automatic expiry of evaluation items (they are kept until replaced or deleted; ADR 0031).
  Live runs reach only hosts on `LAB_LIVE_ALLOWED_HOSTS`; none of a paid provider's is added
  here. A run whose worker stops is failed, not resumed.
- **`Idempotency-Key` and a client `x-tenax-request-id` are ignored.**
- **Text only.** No tools, `response_format`, images or other parameters outside
  the documented subset.
- **The development stack is not the pilot shape.** It uses published placeholder
  secrets in the environment, plain HTTP and loopback ports; `deploy/staging` is the shape
  to run ([ADR 0040](docs/adr/0040-a-production-like-staging-stack.md)). The control API
  and the jobs still share one database role that owns the schema. The console's
  Content-Security-Policy allows inline scripts, because nonces would turn off static
  rendering (ADR 0037). `/metrics` has no authentication beyond its unpublished port.
- **One host, no SLA.** Staging is one machine with Compose: no high availability, backups
  are daily logical dumps, and the load-test figures are from one development machine
  ([pilot operating envelope](docs/operations/pilot-envelope.md)). Nothing has been deployed
  to a hosted environment.
- **Redis is a dependency of every governed request.** While it is unreachable the
  gateway refuses traffic (it fails closed by design). It runs without persistence.
- **The real-model check is not in CI.** CI has no Ollama; `smoke --local-llm`
  is a local check.
- **ESLint 9 and TypeScript 5** are used because the current majors are not
  yet supported by `eslint-config-next` (ADR 0005). The web app audits clean, dev
  tooling included: `npm audit` and `npm audit --omit=dev` both report 0
  vulnerabilities (Next.js 16.5.1, `eslint` 9.39.5, `typescript-eslint` 8.75.0). The
  two dev-only issues left after the Next.js upgrade, `cross-spawn` 7.0.6 (critical,
  through `eslint`) and `minimatch` 10.2.6 (moderate, through `typescript-eslint` in
  `eslint-config-next`), were cleared with `npm audit fix` inside the declared
  ranges; only the lockfile changed (`cross-spawn` 7.1.2, `minimatch` 11.0.12).
