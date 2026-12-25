# Architecture overview

Tenax is an intelligent AI model routing gateway. An application calls one
OpenAI-style endpoint; the routing engine (AdaptiveRouter) picks which model
serves each request, and the decision is recorded so it can be inspected. The
full product and engineering specification is [`SPEC.md`](../../SPEC.md).

## Target architecture: data plane and control plane

This is the request path from SPEC.md section 3.2. It is the design every phase
builds toward, not a description of what exists today.

```mermaid
flowchart TB
    A[Customer application / SDK] --> G[Tenax Gateway API]
    G --> K[Auth, quota and project context]
    K --> V[Request validation and capability detection]
    V --> R[AdaptiveRouter]
    P[(Cached published policies)] --> R
    H[(Health / performance state)] --> R
    C[(Deployment capability catalog)] --> R
    R --> E[Execution / fallback coordinator]
    E --> O[OpenAI adapter]
    E --> N[Anthropic adapter]
    E --> L[Local/mock adapter]
    O --> X[Unified response / SSE]
    N --> X
    L --> X
    X --> A
    E -. async events .-> Q[Telemetry pipeline]
    Q --> DB[(PostgreSQL / analytics)]
    UI[Tenax web control plane] --> CP[Management API]
    CP --> DB
    CP --> P
```

- **Data plane** (gateway): accept a request, validate it, choose a route,
  proxy it, stream the response, fail over safely, meter it.
- **Control plane** (web UI and control API): configure organizations,
  providers, policies, keys and budgets; view usage and experiments.

**The rule that shapes everything else:** a slow dashboard query must never
block the inference data plane. The gateway works from cached policy snapshots
and records telemetry asynchronously; the control plane is allowed to be slow.

## What exists now (Phase 8)

Phase 3 made the platform multi-tenant. Organizations sign in to a console, register
provider accounts whose credentials are sealed so that only the gateway can open them,
declare deployments, map their project's model aliases onto them, publish routing
policies and issue API keys. The gateway authenticates a key to one organization and
project, reads *that project's* catalog, policy and evidence as one snapshot, routes
under the policy in force, opens the chosen deployment's credential for that single
call, and returns or relays the response. The decision is stored with its explanation,
off the response path. Before each upstream call the gateway checks the key's limits and
the deployment's capacity and circuit in Redis, and reserves the attempt's worst-case cost
against the project's budgets in PostgreSQL; if the call fails before the first byte it
retries or falls back to the next eligible deployment (ADRs 0023 to 0025). Every request
and attempt is recorded with its usage and cost, on the request path.

Phase 5 reads those records back. The control API's Insights views (overview, usage, latency,
request history, one request's trace, observe mode) are SQL over the gateway's own rows,
computed when asked, with no copy or rollup in between, so every number on a console page
is the rows ([ADR 0028](../adr/0028-insights-read-model.md)). The gateway is not involved:
a slow dashboard query reads PostgreSQL, never the data plane.

Phase 6 adds Tenax Lab ([ADR 0030](../adr/0030-lab-runs-and-reports.md)). A benchmark,
replay or evaluation run is a row in PostgreSQL; a separate `lab-worker` process executes it,
so nothing long-running touches the gateway's request handlers. When a run is created the
control API asks the gateway for the project's routing snapshot and stores it with the run;
every decision in the run is `adaptive_router.decide()` over that stored document, so the run
can be repeated and checked by its digests. Simulated runs draw outcomes from the declared
priors with a seed; replays decide the project's recorded requests again; live runs,
evaluation runs and the playground send their calls through the gateway's internal Lab
route, which applies the policy to live state and runs the ordinary attempt plan, metering
included, but only to deployments whose host the operator put on `LAB_LIVE_ALLOWED_HOSTS`
(the mock by default). Those calls are ledger rows with `origin = lab`. Evaluation items are
sealed to a key only the worker holds; answers are scored and dropped, and an evaluation run
records a quality result per deployment that quality gates read on the next request
([ADR 0031](../adr/0031-lab-evaluation-data.md)).

Phase 7 hardened this for a pilot: the gateway on its own database role, `/internal` and
metrics on a private port, retention, backups and a staging stack (ADRs 0032 to 0044).

Phase 8 lets a person change a policy with evidence. Quality evidence carries its sample size
and interval ([ADR 0046](../adr/0046-quality-evidence-has-a-sample-size-and-an-interval.md));
a live benchmark says whether one policy is better than another on held-out cases, and whether
the numbers behind a gate hold ([ADR 0049](../adr/0049-showing-that-a-policy-is-better.md)); a
sample of requests can also be sent to the shadow policy's choice, off the response path and
only after an explicit approval ([ADR 0048](../adr/0048-live-shadow-calls.md)); and a canary
serves a share of requests under a candidate version. The `lab-worker` checks a canary's
guardrails and rolls it back, and the gateway stops serving a candidate nobody is checking
([ADR 0047](../adr/0047-policy-canaries.md)). Nothing selects a model by learning
([ADR 0050](../adr/0050-no-contextual-bandit.md)).

```mermaid
flowchart LR
    client["Application / OpenAI SDK"] -- "virtual key: POST /v1/chat/completions" --> gateway
    gateway -- "key, policy pointers, evidence: every request; project catalog: every 2 s" --> pg[(postgres)]
    gateway -- "decisions, usage, key last-use (queued, off the response path)" --> pg
    gateway -- "decide(snapshot)" --> router["adaptive_router (pure)"]
    gateway -- "opens one credential per call (private key)" --> vault["tenax_security vault"]
    gateway -- "HTTP / SSE, with that organization's credential" --> mock[mock-llm]
    gateway -- "HTTP / SSE" --> ollama["Ollama on the host (alias: local)"]
    person[Person] --> browser[Browser]
    browser -- "pages and Server Actions, HttpOnly session cookie" --> web
    web -- "server-side, as the signed-in person" --> control[control-api]
    control -- "management; Insights reads the gateway's records" --> pg
    control -- "seals credentials (public key only)" --> vault
    control -- "POST /internal/v1/probe, /internal/v1/lab/snapshot (bearer token)" --> gateway
    worker["lab-worker"] -- "claims runs, writes results and quality results, checks canaries" --> pg
    worker -- "POST /internal/v1/lab/execute (bearer token)" --> gateway
    worker -. "decides from the stored snapshot" .-> router
    control -. "validates policies with" .-> router
    cli[["policy_cli (operator)"]] --> pg
    migrate[["migrate (one-shot)"]] --> pg
    seed[["seed (one-shot, dev only)"]] --> pg
    redis[(redis)]
```

| Component | State | Target (SPEC.md) |
|---|---|---|
| `gateway` | Bearer auth to a project, per-project aliases and task classes, routing under a versioned policy, observe mode, capability checks, non-streaming and SSE, structured errors, deadlines and cancellation, `GET /v1/models`, credential opened just in time, internal verification route, metadata-only access log; retries, fallback, budgets, rate limits and circuit breakers (Phase 4) | Prometheus metrics and OpenTelemetry traces (SPEC.md 16; not yet placed in a phase, ADR 0029) |
| `adaptive_router` | The pure engine: hard constraints, five strategies, scoring, explanation with decision margin, the quality gate, output-token rule; intervals, canary assignment and the rule for loosened constraints (Phase 8) | Rolling latency and reliability learned from recorded attempts. Open circuits and the budget left are inputs from Phase 4 |
| `tenax_security` | Shared by the gateway and control API: egress rules, virtual-key format and hashing, the credential vault (seal with a public key, open with a private one) | A KMS-backed opener (Phase 7) |
| `providers/` | The typed adapter contract and two adapters, `openai_compatible` and `anthropic` (the native Messages API), each with a free `probe` for verification | Adapters for providers that need request signing |
| catalog | In PostgreSQL, per organization and project: provider accounts, deployments, capability profiles, rate cards, aliases, verification samples | Live health (circuit state is in Redis from Phase 4) |
| `mock-llm` | Deterministic upstream with success, streaming, 429, 503, 400, slow, malformed and truncated-stream fixtures, and an Anthropic-style Messages endpoint (including 529 and in-stream errors); can require a key | Unchanged |
| `control-api` | Management API under `/api/v1`: sign-in and sessions, roles, organizations and members, projects, providers, deployments, aliases, keys, policies, budgets, audit log, Insights (Phase 5), Lab benchmarks, evaluation sets and runs, the playground (Phase 6), canaries, live shadow approval and calibration (Phase 8); Alembic; `policy_cli`; dev seed | Scheduled runs; rubric- or human-graded evaluation |
| `web` | The console: Connect (providers, deployments, aliases, API keys), policies, budgets, projects, team, audit log; Insights (traffic and latency, usage and cost, the Decision Explorer with each request's trace, observe mode) and an overview that leads with the last 24 hours; Lab (benchmarks and their reports and exports, evaluation sets, the playground). Server-rendered, charts included; the browser never calls a backend | Unchanged |
| `postgres` | Tenancy (`organizations`, `projects`, `users`, `organization_memberships`, `sessions`), `virtual_api_keys`, the catalog tables, `routing_policies`, `routing_policy_versions` (immutable), `audit_events`, evidence (`evaluation_sets`, `quality_gate_results`, `output_token_stats`), `routing_decisions`, `shadow_decisions`; from Phase 4 `inference_requests`, `upstream_attempts`, `usage_observations`, `cost_observations`, `budget_accounts`, `budget_periods`, `budget_reservations`; from Phase 6 `benchmark_runs`, `benchmark_results`, `evaluation_items` (sealed), `evaluation_runs`, `evaluation_run_items`, and `inference_requests.origin`; from Phase 8 `policy_canaries`, `live_shadow_configs`, `live_shadow_days`, `live_shadow_results` | The remaining tables from SPEC.md section 12, added by the phase that uses each |
| `redis` | Key rate limits, concurrency leases, deployment rate caps and circuit breakers, shared by every gateway; no persistence, no spend. The gateway fails closed without it | Immutable policy versions are cached in the gateway's process, so Redis is not needed for that |
| `lab-worker` | Section 17.1's `worker`: executes Lab runs from PostgreSQL (`FOR UPDATE SKIP LOCKED`), keeps a heartbeat, opens evaluation items with the only private key for them, checks the guardrails of running canaries; health check on its heartbeat file | Further background work (retention, rollups) when a phase gives it |

Inside the gateway, in request order: `request_validation/body_limit` (size
cap) -> `auth/` (key to organization and project) -> `request_validation/aliases`
(`tenax/auto`, `tenax/<class>`, explicit alias, against *that project's* aliases) ->
`routing/` (the project's catalog, the policy in force and its evidence as one
snapshot, `decide`, the decision queued for recording) -> `providers/` (capability
check, request shaping, the chosen deployment's credential opened for this call
only) -> `execution/dispatcher` (one attempt, one deadline, tightened to the
policy's) or `execution/stream` (first chunk before the response; relay;
interruption convention). Readiness depends only on the gateway's own database
(keys, catalog and routing tables), not on provider health.

Two paths cross the boundary between the services, and both are narrow. A person's
change goes browser -> web server -> control API, each hop re-checking who they are and
what their role allows. A request to verify a provider goes control API -> gateway, the
only service that can open a credential, authenticated with a shared token and answered
in a fixed vocabulary that never includes the provider's reply.

How a decision is made: [`adaptive-router.md`](adaptive-router.md). How policies
are operated: [`docs/operations/routing-policies.md`](../operations/routing-policies.md).
How an organization is set up: [`docs/operations/connect.md`](../operations/connect.md).
How credentials are protected: [`docs/operations/credentials.md`](../operations/credentials.md).
How to read what the gateway did: [`docs/operations/insights.md`](../operations/insights.md).
How to run benchmarks and evaluations: [`docs/operations/lab.md`](../operations/lab.md).

## Where decisions are recorded

Significant choices, and the reasoning behind them, are in
[`docs/adr/`](../adr/). Start with
[ADR 0001](../adr/0001-repository-layout.md); the Phase 1 decisions are ADRs
[0010](../adr/0010-virtual-keys-and-authentication.md) to
[0013](../adr/0013-alias-and-task-class-resolution.md), Phase 2's are
[0014](../adr/0014-adaptive-router-is-a-pure-package.md) to
[0016](../adr/0016-routing-in-the-gateway.md), and Phase 3's are
[0017](../adr/0017-credential-vault.md) (sealed credentials),
[0018](../adr/0018-identity-sessions-and-roles.md) (sign-in, sessions, roles),
[0019](../adr/0019-catalog-in-the-database.md) (the managed catalog),
[0020](../adr/0020-verification-and-multitenancy-in-the-gateway.md) (verification, one
gateway for many organizations),
[0021](../adr/0021-web-console-server-side-only.md) (the console) and
[0022](../adr/0022-management-api-routes-versus-the-spec.md) (where the management routes
differ from SPEC.md 11.1). Phase 4's are
[0023](../adr/0023-attempts-retries-and-fallback.md) to
[0027](../adr/0027-budgets-and-limits-routes-versus-the-spec.md), and Phase 5's are
[0028](../adr/0028-insights-read-model.md) (Insights reads the ledger) and
[0029](../adr/0029-insights-routes-versus-the-spec.md) (its routes and what is left). Phase 6's
are [0030](../adr/0030-lab-runs-and-reports.md) (Lab's runs, labels, worker and live
boundary) and [0031](../adr/0031-lab-evaluation-data.md) (what Lab keeps, and for how long).
Phase 7's are 0032 to [0044](../adr/0044-a-request-waits-out-one-database-timeout.md), and Phase 8's are
[0046](../adr/0046-quality-evidence-has-a-sample-size-and-an-interval.md) to
[0050](../adr/0050-no-contextual-bandit.md).
