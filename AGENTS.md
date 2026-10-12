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
| 1 | Gateway hot path: project-bound virtual keys, validation, `tenax/auto` and `tenax/<task-class>`, provider contract, mock + first real provider (local OpenAI-compatible is fine), sync proxy, SSE relay, structured errors, cancellation. Replaces the Phase 0 dev pass-through. |
| 2 | AdaptiveRouter v1 against one seeded org/project: hard constraints, fixed/priority/cheapest/latency/weighted, policy versions, explanations with decision margin, output-token rule, quality gate (seeded results), observe mode |
| 3 | Connect and multitenancy: orgs/projects/RBAC, encrypted credentials, deployment catalog, key UI |
| 4 | Resilience and governed spend: second native provider, retries, fallback, circuit breakers, rate limits, budgets/reservations |
| 5 | Insights dashboard on real persisted data |
| 6 | Lab: playground, benchmarks, baselines, quality-gate evaluation runs |
| 7 | Hardening and pilot readiness |
| 8 | Adaptive quality optimisation (optional) |

Tenant-owned tables carry `org_id` and `project_id` from Phase 2, so Phase 3
adds multitenancy without a schema rewrite.

## Run, check, test

Everything goes through one stdlib script (no `make`, no `pnpm`; works in
PowerShell, Git Bash and CI):

```bash
uv run scripts/tasks.py install      # locked deps for every service + web
uv run scripts/tasks.py up           # build + start the Compose stack, wait for health
uv run scripts/tasks.py smoke --down # bring up, send the documented request, check, tear down
uv run scripts/tasks.py check        # lint, format --check, typecheck, test, openapi --check
uv run scripts/tasks.py migrate      # alembic upgrade head via the migrate service
uv run scripts/tasks.py openapi      # regenerate OpenAPI baselines after an API change
```

`lint`, `format [--check]`, `typecheck`, `test`, `down [--volumes]` also exist.
Before reporting work as done, run `check` **and** `smoke` and state the real
results; if something could not be run, say so and why. Docker Desktop must be
running; if the daemon is not reachable, stop and ask rather than shipping an
unverified change.

Host ports (all 127.0.0.1): web 13000, gateway 18080, control API 18081,
mock-llm 18090, Postgres 15432, Redis 16379. In PowerShell use `curl.exe`.

## Layout

```text
services/gateway/      FastAPI data plane (package `app`)
services/control_api/  FastAPI control plane + Alembic (package `app`)
services/mock_llm/     deterministic upstream with a scenario registry
apps/web/              Next.js control-plane shell
packages/schemas/      checked-in OpenAPI baselines
scripts/               tasks.py (runner), smoke.py (stack smoke test)
docs/                  architecture/, adr/, api/, operations/
```

Each Python service is its own uv project (`pyproject.toml`, `uv.lock`,
`.venv`, Dockerfile); they are not a workspace (ADR 0001). Create directories
and files only when something uses them.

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

**Database**
- Schema changes are Alembic revisions in `services/control_api/migrations`.
  The application never creates or alters tables. `/health/ready` requires the
  schema to be at head.
- No product table before the phase that uses it (SPEC.md section 12 lists them).

**API contracts**
- OpenAPI baselines in `packages/schemas/openapi/` are checked in and guarded by
  drift tests. After an API change run `tasks.py openapi` and commit the result
  with the change.

**Web**
- Next.js 16 with Cache Components. It differs from earlier majors: read the
  relevant guide in `apps/web/node_modules/next/dist/docs/` before changing web
  code.
- The browser never calls backend services directly; the web server reads them
  using runtime environment variables.
- No fabricated data, sample charts or placeholder numbers. Empty states say
  "no data". No link or button that does not work.
- State is conveyed by text and symbol, never colour alone.

**Docker and ops**
- Pin base images to patch versions. Publish ports on `127.0.0.1` only. Every
  long-running service has a health check. Application containers run as
  non-root with `cap_drop: [ALL]`.
- Line endings are LF everywhere (`.gitattributes`); CRLF breaks scripts inside
  Linux containers.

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
- No arbitrary upstream URLs from inference callers (SSRF). Upstreams are
  operator or admin configured and allow-listed.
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
