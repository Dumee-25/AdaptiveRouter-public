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

## What exists now (Phase 3)

Phase 3 makes the platform multi-tenant. Organizations sign in to a console, register
provider accounts whose credentials are sealed so that only the gateway can open them,
declare deployments, map their project's model aliases onto them, publish routing
policies and issue API keys. The gateway authenticates a key to one organization and
project, reads *that project's* catalog, policy and evidence as one snapshot, routes
under the policy in force, opens the chosen deployment's credential for that single
call, and returns or relays the response. The decision is stored with its explanation,
off the response path. There is still one attempt per request: failover is Phase 4.

```mermaid
flowchart LR
    client["Application / OpenAI SDK"] -- "virtual key: POST /v1/chat/completions" --> gateway
    gateway -- "key, project catalog, policy pointers, evidence: every request" --> pg[(postgres)]
    gateway -- "decisions, usage, key last-use (queued, off the response path)" --> pg
    gateway -- "decide(snapshot)" --> router["adaptive_router (pure)"]
    gateway -- "opens one credential per call (private key)" --> vault["tenax_security vault"]
    gateway -- "HTTP / SSE, with that organization's credential" --> mock[mock-llm]
    gateway -- "HTTP / SSE" --> ollama["Ollama on the host (alias: local)"]
    person[Person] --> browser[Browser]
    browser -- "pages and Server Actions, HttpOnly session cookie" --> web
    web -- "server-side, as the signed-in person" --> control[control-api]
    control --> pg
    control -- "seals credentials (public key only)" --> vault
    control -- "POST /internal/v1/probe (bearer token)" --> gateway
    control -. "validates policies with" .-> router
    cli[["policy_cli (operator)"]] --> pg
    migrate[["migrate (one-shot)"]] --> pg
    seed[["seed (one-shot, dev only)"]] --> pg
    redis[(redis)]
```

| Component | State | Target (SPEC.md) |
|---|---|---|
| `gateway` | Bearer auth to a project, per-project aliases and task classes, routing under a versioned policy, observe mode, capability checks, non-streaming and SSE, structured errors, deadlines and cancellation, `GET /v1/models`, credential opened just in time, internal verification route, metadata-only access log | Fallback and retries, budgets, rate limits, telemetry (Phases 4 and 5) |
| `adaptive_router` | The pure engine: hard constraints, five strategies, scoring, explanation with decision margin, the quality gate, output-token rule | Rolling latency and reliability, health inputs (Phase 4) |
| `tenax_security` | Shared by the gateway and control API: egress rules, virtual-key format and hashing, the credential vault (seal with a public key, open with a private one) | A KMS-backed opener (Phase 7) |
| `providers/` | The typed adapter contract and one adapter, `openai_compatible`, with a free `probe` for verification | OpenAI and Anthropic adapters (Phase 4) |
| catalog | In PostgreSQL, per organization and project: provider accounts, deployments, capability profiles, rate cards, aliases, verification samples | Live health and circuit state (Phase 4) |
| `mock-llm` | Deterministic upstream with success, streaming, 429, 503, 400, slow, malformed and truncated-stream fixtures; can require a bearer key | Unchanged |
| `control-api` | Management API under `/api/v1`: sign-in and sessions, roles, organizations and members, projects, providers, deployments, aliases, keys, policies, audit log; Alembic; `policy_cli`; dev seed | Insights and Lab endpoints (Phases 5, 6) |
| `web` | The console: Connect (providers, deployments, aliases, API keys), policies, projects, team, audit log, an overview and live health. Server-rendered; the browser never calls a backend | Insights and Lab (Phases 5, 6) |
| `postgres` | Tenancy (`organizations`, `projects`, `users`, `organization_memberships`, `sessions`), `virtual_api_keys`, the catalog tables, `routing_policies`, `routing_policy_versions` (immutable), `audit_events`, evidence (`evaluation_sets`, `quality_gate_results`, `output_token_stats`), `routing_decisions`, `shadow_decisions` | The remaining tables from SPEC.md section 12, added by the phase that uses each |
| `redis` | Running and health-checked, **not used yet** | Rate limits and circuit state (Phase 4). Immutable policy versions are cached in the gateway's process, so Redis is not needed for that |
| `worker` | Not present | Added when a phase gives it work |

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
differ from SPEC.md 11.1).
