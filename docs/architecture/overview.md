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

## What exists now (Phase 2)

Phase 2 puts AdaptiveRouter on the hot path. An authenticated request is
validated, the policy in force and its evidence are read as one snapshot, the
engine drops candidates that break a hard constraint and picks among the rest,
and the chosen deployment is called through the provider contract and returned as
JSON or relayed as SSE. The decision is stored with its explanation, off the
response path. There is one attempt: failover is Phase 4.

```mermaid
flowchart LR
    client["Client / OpenAI SDK"] -- "Bearer key: POST /v1/chat/completions" --> gateway
    gateway -- "key lookup, policy pointers and evidence, every request" --> pg[(postgres)]
    gateway -- "decisions, shadow decisions, usage (queued, off the response path)" --> pg
    gateway -- "decide(snapshot)" --> router["adaptive_router (pure)"]
    gateway -- "deployment catalog (file)" --> gateway
    gateway -- "HTTP / SSE" --> mock[mock-llm]
    gateway -- "HTTP / SSE" --> ollama["Ollama on the host (alias: local)"]
    browser[Browser] --> web
    web -- "server-side GET /health/ready" --> gateway
    web -- "server-side GET /health/ready" --> control[control-api]
    control --> pg
    control -. "validates policies with" .-> router
    cli[["policy_cli (operator)"]] --> pg
    migrate[["migrate (one-shot)"]] --> pg
    seed[["seed (one-shot, dev only)"]] --> pg
    redis[(redis)]
```

| Component | State | Target (SPEC.md) |
|---|---|---|
| `gateway` | Bearer auth, alias and task class resolution, routing under a versioned policy, observe mode, capability checks, non-streaming and SSE, structured errors, deadlines and cancellation, `GET /v1/models`, metadata-only access log | Fallback and retries, budgets, rate limits, telemetry (Phases 4 and 5) |
| `adaptive_router` | The pure engine: hard constraints, five strategies, scoring, explanation with decision margin, the quality gate, output-token rule | Rolling latency and reliability, health inputs (Phase 4) |
| `providers/` | The typed adapter contract and one adapter, `openai_compatible` | OpenAI and Anthropic adapters (Phases 3, 4) |
| deployment catalog | A validated JSON file with declared prices, latency priors and capabilities | The managed catalog with verified capability profiles and rate cards (Phase 3) |
| `mock-llm` | Deterministic upstream with success, streaming, 429, 503, 400, slow, malformed and truncated-stream fixtures | Unchanged |
| `control-api` | Health, database, Alembic (tenancy, keys, policies, evidence, decisions), policy lifecycle and `policy_cli`, dev seed | Management API under `/api/v1` (Phase 3 onward) |
| `web` | Shell showing live gateway and control API readiness | Connect, Insights, Lab (Phases 3, 5, 6) |
| `postgres` | `organizations`, `projects`, `virtual_api_keys`, `routing_policies`, `routing_policy_versions` (immutable), `audit_events`, `evaluation_sets`, `quality_gate_results`, `output_token_stats`, `routing_decisions`, `shadow_decisions` | The remaining tables from SPEC.md section 12, added by the phase that uses each |
| `redis` | Running and health-checked, **not used yet** | Rate limits and circuit state (Phase 4). Immutable policy versions are cached in the gateway's process, so Redis is not needed for that |
| `worker` | Not present | Added when a phase gives it work |

Inside the gateway, in request order: `request_validation/body_limit` (size
cap) -> `auth/` (key to project context) -> `request_validation/aliases`
(`tenax/auto`, `tenax/<class>`, explicit alias) -> `routing/` (the policy in
force and its evidence as one snapshot, `decide`, the decision queued for
recording) -> `providers/` (capability check, request shaping) ->
`execution/dispatcher` (one attempt, one deadline, tightened to the policy's) or
`execution/stream` (first chunk before the response; relay; interruption
convention). Readiness depends only on the gateway's own database (keys and
routing tables), not on provider health.

How a decision is made: [`adaptive-router.md`](adaptive-router.md). How policies
are operated: [`docs/operations/routing-policies.md`](../operations/routing-policies.md).

## Where decisions are recorded

Significant choices, and the reasoning behind them, are in
[`docs/adr/`](../adr/). Start with
[ADR 0001](../adr/0001-repository-layout.md); the Phase 1 decisions are ADRs
[0010](../adr/0010-virtual-keys-and-authentication.md) to
[0013](../adr/0013-alias-and-task-class-resolution.md), and Phase 2's are
[0014](../adr/0014-adaptive-router-is-a-pure-package.md) to
[0016](../adr/0016-routing-in-the-gateway.md).
