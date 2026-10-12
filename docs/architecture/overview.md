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

## What exists now (Phase 1)

Phase 1 is the gateway hot path: an authenticated request is validated,
resolved to a deployment, sent through the provider contract, and returned as
JSON or relayed as SSE. There is no routing choice yet.

```mermaid
flowchart LR
    client["Client / OpenAI SDK"] -- "Bearer key: POST /v1/chat/completions" --> gateway
    gateway -- "key lookup, every request" --> pg[(postgres)]
    gateway -- "deployment catalog (file)" --> gateway
    gateway -- "HTTP / SSE" --> mock[mock-llm]
    gateway -- "HTTP / SSE" --> ollama["Ollama on the host (alias: local)"]
    browser[Browser] --> web
    web -- "server-side GET /health/ready" --> gateway
    web -- "server-side GET /health/ready" --> control[control-api]
    control --> pg
    migrate[["migrate (one-shot)"]] --> pg
    seed[["seed (one-shot, dev only)"]] --> pg
    redis[(redis)]
```

| Component | State | Target (SPEC.md) |
|---|---|---|
| `gateway` | Bearer auth, alias and task class resolution, capability checks, non-streaming and SSE, structured errors, deadlines and cancellation, `GET /v1/models`, metadata-only access log | AdaptiveRouter, policies, fallback and retries, budgets, rate limits, telemetry (Phases 2 to 5) |
| `providers/` | The typed adapter contract and one adapter, `openai_compatible` | OpenAI and Anthropic adapters (Phases 3, 4) |
| deployment catalog | A validated JSON file | The managed catalog with capability profiles and rate cards (Phase 3) |
| `mock-llm` | Deterministic upstream with success, streaming, 429, 503, 400, slow, malformed and truncated-stream fixtures | Unchanged |
| `control-api` | Health, database, Alembic with tenancy and key tables, dev seed | Management API under `/api/v1` (Phase 3 onward) |
| `web` | Shell showing live gateway and control API readiness | Connect, Insights, Lab (Phases 3, 5, 6) |
| `postgres` | `organizations`, `projects`, `virtual_api_keys` | The remaining tables from SPEC.md section 12, added by the phase that uses each |
| `redis` | Running and health-checked, **not used yet** | Policy cache, rate limits, circuit state (Phases 2, 4) |
| `worker` | Not present | Added when a phase gives it work |

Inside the gateway, in request order: `request_validation/body_limit` (size
cap) -> `auth/` (key to project context) -> `request_validation/aliases`
(`tenax/auto`, `tenax/<class>`, explicit alias) -> `providers/` (capability
check, request shaping) -> `execution/dispatcher` (one attempt, one deadline)
or `execution/stream` (first chunk before the response; relay; interruption
convention). Readiness depends only on the gateway's own database, not on
provider health.

## Where decisions are recorded

Significant choices, and the reasoning behind them, are in
[`docs/adr/`](../adr/). Start with
[ADR 0001](../adr/0001-repository-layout.md); the Phase 1 decisions are ADRs
[0010](../adr/0010-virtual-keys-and-authentication.md) to
[0013](../adr/0013-alias-and-task-class-resolution.md).
