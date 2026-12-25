# AGENTS.md

Working rules for coding agents on Tenax. `CLAUDE.md` imports this file.

## What this is, and what it is not

Tenax is an **AI model routing gateway**: applications call one OpenAI-style
endpoint, and the routing engine (AdaptiveRouter) chooses which upstream
model/provider serves each request under policy, with the decision recorded.
Modules: **Connect** (providers, keys), **Insights** (traces, analytics),
**Lab** (benchmarks, comparisons).

It is **not** a warehouse, ERP, fulfilment, staff-allocation or business
operations product. If code or UI starts to look like one, stop and fix course.

## Source of truth

- [`SPEC.md`](SPEC.md) (v2.1) is the specification. Read sections 0, 19 and 23
  before starting a phase, and the sections a task touches in full.
- **Do not edit `SPEC.md`.** If you find a contradiction or a gap, record it in
  an ADR and in your report so the owner decides.
- Where a prompt and the spec disagree about the scope of a phase, the prompt
  wins; for everything else the spec wins.
- Decisions are recorded in [`docs/adr/`](docs/adr/). Add a short ADR for any
  significant choice, especially a deviation from the spec or from a default.

## Phase order

Build in this order, one phase per session, and do not scaffold later phases.
A phase is done only when its listed checks have been **run** and pass.

| Phase | Scope |
|---|---|
| 0 | Repository and contracts. **Done.** |
| 1 | Gateway hot path: project-bound virtual keys, validation, `tenax/auto` and `tenax/<task-class>`, provider contract, mock + local OpenAI-compatible provider, sync proxy, SSE relay, structured errors, cancellation. **Done.** |
| 2 | AdaptiveRouter v1 against one seeded org/project: hard constraints, fixed/priority/cheapest/latency/weighted, policy versions, explanations with decision margin, output-token rule, quality gate (seeded results), observe mode. **Done.** |
| 3 | Connect and multitenancy: orgs/projects/RBAC, sealed credentials, managed deployment catalog and aliases, provider verification, key and policy UI. **Done.** |
| 4 | Resilience and governed spend: second native provider, retries, fallback, circuit breakers, rate limits, budgets/reservations. **Done.** |
| 5 | Insights dashboard on real persisted data: request history, cost by project and model, latency and error charts, traces with the attempt waterfall, decision explanations, observe-mode comparison, alerts. **Done.** |
| 6 | Lab: playground, benchmarks, baselines, quality-gate evaluation runs. **Done.** |
| 7 | Hardening and pilot readiness: gateway database role, private listener and metrics, decision with every routed request, account hardening, retention, backups and restore drill, security and load tests, scanning, staging behind TLS, runbooks and the pilot envelope. **Done.** |
| 8 | Adaptive quality optimisation: quality evidence with sample sizes and intervals, paired comparisons on held-out cases with failure analysis, calibration, approved live shadow calls, policy canaries with rollback. No contextual bandit (ADR 0050). **Done.** |

Tenant-owned tables carry `org_id` and `project_id` from Phase 2, so Phase 3
added multitenancy without a schema rewrite.

## Run, check, test

Everything goes through one stdlib script (no `make`, no `pnpm`; works in
PowerShell, Git Bash and CI):

```bash
uv run scripts/tasks.py install      # locked deps for every service + web
uv run scripts/tasks.py up           # build + start the Compose stack, wait for health
uv run scripts/tasks.py smoke --down # bring up, exercise the gateway end to end, tear down
uv run scripts/tasks.py smoke --local-llm  # ...and call the real local model (host Ollama)
uv run scripts/tasks.py check        # lint, format --check, typecheck, test, openapi --check
uv run scripts/tasks.py migrate      # alembic upgrade head via the migrate service
uv run scripts/tasks.py openapi      # regenerate OpenAPI baselines after an API change
uv run scripts/tasks.py scan         # pip-audit, npm audit, gitleaks
uv run scripts/tasks.py load --failures --rate 20   # paced + saturating load, failures (stack up)
uv run scripts/tasks.py restore-drill      # back up, restore into a throwaway database, compare
uv run scripts/tasks.py staging init|up|check|down  # the production-like stack (deploy/staging)
```

`lint`, `format [--check]`, `typecheck`, `test`, `down [--volumes]`, `backup` also exist.
Before reporting work as done, run `check` **and** `smoke` and state the real
results; if something could not be run, say so and why. Docker Desktop must be
running; if the daemon is not reachable, stop and ask rather than shipping an
unverified change.

Host ports (all 127.0.0.1): web 13000, gateway 18080, control API 18081,
mock-llm 18090, Postgres 15432, Redis 16379. In PowerShell use `curl.exe`. The gateway's
internal port (9090: `/internal`, `/metrics`) is not published. Staging publishes only
Caddy: console https://localhost:18443, gateway https://localhost:18444; its generated
secrets are in the git-ignored `deploy/staging/secrets/` and must never be printed or
committed.
The development key is `tx_test_dev_only_key_for_local_use_0000000000000000000`
(a published placeholder; the seed job registers it). The console's seeded owner is
`admin@tenax.local` (password in `.env.example`, also a published placeholder). Never
use a real credential in a check; the mock upstream accepts the two
`DEV_MOCK_PROVIDER_KEY*` placeholders.

The owner's machine has Ollama running on the host, reached from containers as
`host.docker.internal:11434` (catalog alias `local`, model `llama3.2:latest`).
Use only **local** models for checks. Models whose name ends in `:cloud` proxy to
a third party and must not be used for tests; do not make paid API calls.

## Layout

```text
services/gateway/      FastAPI data plane (package `app`)
services/control_api/  FastAPI control plane: identity, Connect, policies, keys, budgets,
                       audit, Insights, Lab (and the `lab-worker` process, `app.lab.worker`),
                       Alembic, dev seed (package `app`)
services/mock_llm/     deterministic upstream with a scenario registry
apps/web/              Next.js console (server-rendered; the browser never calls a backend)
packages/adaptive_router/  pure routing engine + policy schema (package `adaptive_router`)
packages/tenax_security/   egress rules, virtual keys, credential vault, Lab data sealing
                           (package `tenax_security`)
packages/schemas/      checked-in OpenAPI baselines
scripts/               tasks.py (runner), smoke*.py (stack smoke test), staging.py, backup.py,
                       load.py
deploy/staging/        production-like Compose file and Caddyfile (secrets/ is git-ignored)
examples/typescript/   the OpenAI SDK for Node against the gateway (run by smoke)
docs/                  architecture/, adr/, api/, operations/; CHANGELOG.md at the root
```

Each Python service is its own uv project (`pyproject.toml`, `uv.lock`,
`.venv`, Dockerfile); they are not a workspace (ADR 0001). `adaptive_router` and
`tenax_security` are path dependencies of the gateway and the control API, so those
two images are built from the **repository root** (their `Dockerfile.dockerignore`
is an allowlist). Create directories and files only when something uses them.

## Conventions

**Python**
- Python 3.13, uv with committed lockfiles, ruff (lint + format, line length
  100), mypy `strict`, pytest. New dependency: add to `pyproject.toml`, run
  `uv lock`, commit the lockfile.
- HTTP client is **httpx2**, not httpx (ADR 0003). Tests inject
  `httpx2.MockTransport`; `respx` does not apply.
- Settings come from environment variables through `pydantic-settings`. Never
  hard-code credentials or URLs a request could influence.
- Errors use the SPEC.md 5.8 envelope via `GatewayError`. Messages never contain
  request content, upstream bodies, upstream URLs or credentials.
- Use `Decimal` for money. Use `expect`-style explicit checks, not `assert`, in
  non-test code that must run under `-O`.
- Request and response models are strict; fields outside the documented subset
  are rejected with `UNSUPPORTED_FEATURE`, never dropped.

**Gateway**
- Request path: `request_validation/body_limit` -> `auth/` -> `coordination/`
  (key limits) -> `request_validation/aliases` -> `routing/` (snapshot, decision) ->
  `execution/attempts` (the attempt plan; per attempt: deployment admission, budget
  reservation, `providers/` request shaping with the deployment's credential opened
  for that call only, then `execution/dispatcher` or `execution/stream`, then
  metering). Keep that layering: adapters never import from `api/`.
- Attempts (ADR 0023): retry only transient failures, fall back before the first
  byte only, within `max_total_attempts` and one deadline; a named alias is never
  replaced. Every attempt, skipped ones included, is recorded.
- Shared state (ADR 0024): key limits, deployment concurrency and rate caps, and
  circuit breakers live in Redis (`app/coordination/`), through atomic Lua scripts
  with TTLs on every key. **Fail closed**: Redis unreachable -> retryable 503, never
  unlimited traffic. Nothing in Redis is spend.
- Spend (ADR 0025): budget reservations, settlement and metering (`app/metering/`) are
  written to PostgreSQL **on the request path**, not through the queue. Unable to
  begin the request record or reserve -> retryable 503 before any upstream call. Money
  is `Decimal`; an unreported cost is charged at its upper bound and marked
  uncertain, never zero.
- Routing (ADR 0014, 0016): the engine is pure and takes one snapshot; everything
  that reads or writes state is in `app/routing/`. A governed request is never
  served ungoverned (routing state unreadable -> retryable 503, no policy ->
  `POLICY_NOT_FOUND`). Decisions, shadow evaluations and output-length observations
  are recorded **off the response path** through a bounded queue and may be dropped
  under load, never the request. Put no request content in a decision record.
- A new reason code or selection reason is a change to the explanation schema:
  bump its `schema_version`, update `docs/architecture/adaptive-router.md`, and
  never rewrite stored decisions.
- Uncertainty (ADR 0046) comes from `adaptive_router.statistics` only, at one level (95%).
  Do not write another interval or test elsewhere, in Python, SQL or TypeScript.
- Canaries (ADR 0047): the arm is a hash of recorded ids, never a random draw, and is written
  in the ledger row. The candidate may loosen no hard constraint (`loosened_constraints`: a
  new constraint field must be added there). It is served only while the guardrails were
  checked within `GUARDRAIL_MAX_AGE_SECONDS`. The canary is read in the policy pointer's own
  statement; keep it so.
- Live shadow (ADR 0048) runs after the served response, from a bounded queue that drops. A
  call needs an approval in force, a host on `LIVE_SHADOW_ALLOWED_HOSTS`, the *served* policy's
  permission for that deployment, and room in the daily limit, charged before the call. Store
  outcomes, never a request or an answer. Its ledger rows have `origin = 'shadow'`.
- A new provider is a new adapter satisfying `providers/base.ProviderAdapter`,
  with contract tests against `httpx2.MockTransport` fixtures. Do not branch on
  provider type anywhere above the adapter.
- The catalog is per organization and project and lives in the database (provider
  accounts, deployments, capability profiles, rate cards, aliases; ADR 0019), managed
  through the control API. The development stack seeds it from
  `services/control_api/seed_data/catalog.json`. The gateway reads a project's catalog
  on every request, never from a file or the environment. A new upstream host is added
  by the operator to `UPSTREAM_ALLOWED_HOSTS`; organizations choose among those and
  cannot add one. Timeouts must satisfy `connect < first byte <= request deadline`.
- Provider credentials (ADR 0017): the control API holds only public keys and seals; the
  gateway holds the private keys and opens a credential in one place
  (`providers/credentials.py`), for the one deployment being called, and keeps nothing.
  A sealed value is bound to its organization and account. **No provider credential is
  read from the environment** (only the clearly marked `DEV_*` placeholders, and only
  when `APP_ENV=development`). A credential never appears in a response, log, error,
  audit event, test assertion message or fixture other than a published placeholder.
- Verifying a provider account is the gateway's job (`/internal/v1/probe`, ADR 0020): it
  answers with a code from a fixed vocabulary and never returns the provider's reply.
- A stream's first chunk is read before the response starts, so early failures
  stay ordinary JSON errors. After that, failures are an in-stream
  `STREAM_INTERRUPTED` event and no `[DONE]` (ADR 0012). Never fall back to
  another model after the first chunk.
- Keys, policy pointers, evidence and budgets are read on every request and not
  cached (ADR 0010). The project's catalog is kept per gateway process for at most
  `CATALOG_CACHE_SECONDS` (2 s by default, ADR 0043), keyed by project only, never
  served past that time, and immutable once built; anything that must apply at once
  (a revoked key, a policy rollback, a budget) stays out of it. A smoke check that edits
  a catalog in the database waits out the cache (`smoke_connect.wait_for_the_catalog`).
  The gateway's table definitions in `app/auth/tables.py`, `app/routing/tables.py` and
  `app/metering/tables.py` mirror the control API's migrations; change them together
  and run `smoke` against real PostgreSQL, which reads the decision, catalog, attempt
  and budget tables back.
- Readiness depends on the gateway's own database and Redis, never provider health.
- A request waits out one database timeout at most (ADR 0044). The pool's connections
  are `app.database.CloseOnCancelConnection`, which closes a cancelled query's connection
  at once instead of letting psycopg try for up to 10 s to cancel it, so `asyncio.timeout`
  is the most a call waits. After one timeout the runner's `database_timed_out` skips the
  request's later records and refuses a reservation it still needs. After a psycopg
  upgrade, re-read `AsyncConnection.wait` and run `tasks.py load --failures`, whose
  database pause checks this.
- Reads on the request path go through the store's autocommit view (`self._reads`, ADR
  0042): no `BEGIN`/`ROLLBACK` round trips, and no `ROLLBACK` to make psycopg forget the
  statements it prepared. What a decision needs besides the catalog is one statement
  (`routing/store._state_statement`): add to it rather than beside it.
- Rows written together are one statement that commits by itself (`app/writes.py`, ADR
  0045), and the attempt that ends a request is written with its outcome
  (`attempts.close_request`). Budget holds and settlements are one statement each
  (`app/metering/budgets.py`) that locks the project's counters in the order of their
  budgets' ids: never hold those rows across a round trip. A statement is built once
  (`functools.cache`) with named parameters, none of them named like a column it inserts.
  SQLite cannot run these, so the unit tests take another path: run `smoke` after any
  change to them.
- A served request makes about 8 round trips to PostgreSQL and Redis, and each one costs
  latency for every request it overlaps, so do not add one without a reason; check
  `tasks.py load --rate 20` still passes.
- The gateway connects as `tenax_gateway` (ADR 0032). A new table the gateway reads or
  writes needs a `GRANT ... TO tenax_gateway` in the migration that creates it (as
  `0010_hardening.py` does, PostgreSQL only); `test_database_grants` and the smoke test
  check them. Never grant it `users`, `sessions`, `audit_events` or DDL.
- `/internal/...` and `/metrics` are served only on `INTERNAL_PORT` (ADR 0033). A metric
  label takes values from a fixed vocabulary, never a name a tenant chose.
- A routed request's decision is written with its ledger row (ADR 0034); only off-path
  telemetry may go through the bounded queue.

**Control API**
- Every route that touches tenant data derives the organization from the resource it
  names and checks the caller's membership (`app/identity/deps.py`). A non-member
  gets `404 NOT_FOUND`, the same as a missing resource; `403 FORBIDDEN` is only for
  members whose role lacks the permission. Never trust an `organization_id` in a
  body on its own. Add a permission to `identity/rbac.py` (and
  `apps/web/src/lib/permissions.ts`) instead of checking a role name.
- A change to security-relevant state writes an `audit_events` row in the same
  transaction (`app/audit.py`): identifiers and versions, never secrets or content.
- Request bodies are strict (unknown fields rejected). Error messages name fields and
  constraints, never the value sent. Lists are paginated (`limit` 1 to 100, `offset`).
- A new or changed endpoint needs tests for success, the role boundary and the
  cross-tenant case; regenerate the baselines (`tasks.py openapi`) and update
  `docs/api/control-api.md`.
- Insights (`app/insights/`, ADR 0028) is SQL over the gateway's ledger at read time:
  no rollup, cache or copy, and no write. Every query starts from the organization (and
  project) the caller may see, and names are looked up within that organization. Spend
  is always split into `calculated_usd` and `upper_bound_usd` (uncertain), latency is
  exact nearest-rank with its sample count, and estimates are labelled `estimated`. A
  missing decision is reported, never hidden. `insights.read`, `spend.read` and
  `traces.read` decide what a role sees; omit spend (`null`) rather than refuse a view.
  The smoke test compares every view with the same query in PostgreSQL; keep it so.

**Lab** (ADR 0030, 0031)
- Every number says how it was obtained: a run is `simulated`, `replayed` or `live measured`,
  and every result row is `simulated`, `estimated` or `measured`. Never present a simulated
  or estimated number as a measurement or a saving; a replay claims an outcome only where
  the policy chose what was served. Reports carry their caveats.
- Runs execute in the `lab-worker` process, never in a request handler or on the gateway's
  request path. The same process checks canary guardrails (`app/canaries.py`). A run's routing snapshot is captured from the gateway when the run is
  created and stored with it; every decision is `decide()` over that stored document.
  Policies are pinned versions; workloads are versioned synthetic files with a digest;
  simulated draws are hashes of (seed, purpose, sample, deployment, attempt), never a shared
  generator, so reruns reproduce the results digest. Keep it that way.
- Lab never calls a provider itself. Live calls go through the gateway's
  `/internal/v1/lab/execute`, which applies the policy to live state and runs the ordinary
  attempt plan and metering, and only to hosts on `LAB_LIVE_ALLOWED_HOSTS` (the mock by
  default). Adding a paid provider's host is the owner's spend and privacy decision: do not.
  Live runs need `lab.run_live`, `confirm_billable` and a limit covering the estimated bound.
- Evaluation items and instructions are sealed with `tenax_security.lab_data` to keys only
  the worker holds. No route, log, error, audit event or fixture returns an item, an
  instruction, a workload prompt or an answer; store only outcomes. Lab's calls are ledger
  rows with `origin = 'lab'` and no content; replays read `origin = 'api'` only.
- A comparison (ADR 0049) exists for live runs only, counts each case once, treats a refusal
  or a failure as wrong, and claims an improvement only when the interval excludes zero, the
  exact test agrees, the cases were held out and no hard constraint was loosened. "Not shown"
  is never reported as "no difference". Do not edit `intent-held-out` or copy its cases into an
  evaluation set or a mock rule: it is only worth something while nothing was fitted to it.
- Agreement between two answers, and a canary within its guardrails, are not answer quality;
  never label them so.
- A change to the report's shape updates `apps/web/src/lib/lab.ts` (`readReport`) and the
  comparison in `scripts/smoke_lab.py`.

**Database**
- Schema changes are Alembic revisions in `services/control_api/migrations`.
  The application never creates or alters tables. `/health/ready` requires the
  schema to be at head.
- Published policy versions are immutable (a PostgreSQL trigger enforces it).
  Change what serves by moving a pointer through `app/policies.py` /
  `app.policy_cli`, which writes an audit event; never `UPDATE` a version.
- Constraint names must fit PostgreSQL's 63 characters. SQLite does not
  enforce it, so the offline PostgreSQL render in `test_migrations.py` is what
  catches it.
- No product table before the phase that uses it (SPEC.md section 12 lists them).
- Tenant-owned tables carry `org_id` (and `project_id` when project-scoped) and
  composite foreign keys, so a row cannot point at another organization's parent.
  Deleting something that others reference means deleting the dependents first;
  `smoke` proves the order against real PostgreSQL.
- A new table of request metadata belongs in `app/retention.py`'s deletion order
  (ADR 0039), and the restore drill compares every table's rows.

**API contracts**
- OpenAPI baselines in `packages/schemas/openapi/` are checked in and guarded by
  drift tests. After an API change run `tasks.py openapi` and commit the result
  with the change.

**Web**
- Next.js 16 with Cache Components. It differs from earlier majors: read the
  relevant guide in `apps/web/node_modules/next/dist/docs/` before changing web
  code.
- The browser never calls backend services directly; the web server reads them
  using runtime environment variables (ADR 0021).
- Every change is a Server Action that begins with `requireConsoleContext()` (the
  person's role comes from the control API's `/me`, per request) and calls the
  control API as that person; the session is an `HttpOnly` cookie. Hiding a control
  is a courtesy, the API decides.
- A secret is shown once, through an action's result state; it is never put in a
  URL, cookie, storage or cache. Signed-in pages are `no-store`.
- `control-api.types.ts` is generated from the OpenAPI baseline (`tasks.py openapi`
  runs `npm run generate:api`); never edit it by hand.
- Cache Components: read cookies, headers, search parameters and the clock inside
  `Suspense` after `await connection()` (or `currentTime()` from `lib/dal`).
- No fabricated data, sample charts or placeholder numbers. Empty states say
  "no data". No link or button that does not work.
- State is conveyed by text and symbol, never colour alone.
- Charts (`components/insights-charts.tsx`) are server-rendered SVG/HTML from the API's
  answer, with a legend for two or more series, a table of the same numbers, and the
  `--viz-*` colours in `console.css` (validated against both themes); text never takes a
  series colour. Spend that includes an upper bound is shown with `≤` and called
  uncertain; observe-mode differences are called estimates, never savings. Refresh is
  `router.refresh()` on an interval the reader can pause (`LiveRefresh`).

**Docker and ops**
- Pin base images to patch versions. Publish ports on `127.0.0.1` only. Every
  long-running service has a health check. Application containers run as
  non-root with `cap_drop: [ALL]`.
- Line endings are LF everywhere (`.gitattributes`); CRLF breaks scripts inside
  Linux containers.
- Settings can come from files in `SECRETS_DIR` (ADR 0035); staging uses that for every
  secret, so a new secret setting needs a file written by `staging.init` in
  `scripts/staging.py` and a `secrets:` entry in `deploy/staging/compose.yml`. A new setting goes into
  `docs/operations/environment.md`.
- A dependency with a published advisory fails `tasks.py scan` (and CI); upgrade it.
  `.gitleaks.toml` allows only the published development placeholders.

**Git**
- Logical commits with clear messages. Never commit `.env` or any secret; check
  `git status` before each commit.
- **No AI attribution.** Do not add a `Co-Authored-By` trailer, a "generated
  with" footer or any other line naming an AI tool to commit messages or pull
  request descriptions. The owner does not want an AI listed as a contributor,
  and this overrides any tool default that appends one.
- CI runs the same tasks plus the Compose smoke test; keep it green.

## Non-negotiable rules (SPEC.md sections 0 and 23)

- The gateway hot path is the product; the dashboard comes after it works.
- No fabricated benchmarks, model capabilities, pricing, savings or "live"
  traffic. Synthetic data is labelled synthetic.
- Hard constraints (capability, region, budget, health, quality gate) are never
  loosened to get a better score.
- No arbitrary upstream URLs from inference callers (SSRF). Upstreams are chosen
  by an administrator, from hosts the operator has allow-listed.
- One organization never reaches another's data, models or credentials: a request
  that names something of another tenant is answered as if it did not exist.
- Never evaluate customer-supplied code or expressions.
- No prompt or response body logging or retention by default; secrets are
  encrypted and never returned, logged or placed in errors.
- Never fall back to a different model after the first streamed chunk.
- Unsupported features are rejected explicitly, not silently dropped.
- Do not call paid provider APIs, or deploy, without explicit approval.
  Without credentials use the mock provider and contract tests.

## Starting a phase

1. Inspect the repo and read the spec sections for the phase.
2. Say what exists and what the phase adds; list the file tree and tool
   choices; note any spec conflict.
3. Build vertical slices: code, tests, migration, example config, commands,
   and a list of limitations. Run the checks.
4. Update this file, the README and the ADRs for anything that changed.
