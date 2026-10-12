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

## What exists in Phase 0

Phase 0 is the repository foundation. It runs a real request through real HTTP
hops, but there is no routing, auth or provider yet.

```mermaid
flowchart LR
    client[Client: curl / SDK] -- "POST /v1/chat/completions" --> gateway
    browser[Browser] --> web
    web -- "server-side GET /health/ready" --> gateway
    web -- "server-side GET /health/ready" --> control[control-api]
    gateway -- "development-only pass-through" --> mock[mock-llm]
    control --> pg[(postgres)]
    migrate[["migrate (one-shot)"]] --> pg
    redis[(redis)]
```

| Component | Phase 0 state | Target (SPEC.md) |
|---|---|---|
| `gateway` | Health endpoints and a **development-only** `POST /v1/chat/completions` that validates the request and forwards it to one configured upstream | Auth, AdaptiveRouter, adapters, fallback, SSE (Phases 1, 2, 4) |
| `mock-llm` | Deterministic upstream with a scenario registry (one scenario: `success`) | Failure and streaming fixtures (Phase 1) |
| `control-api` | Health endpoints, database connection, Alembic baseline | Management API under `/api/v1` (Phase 3 onward) |
| `web` | Shell showing live gateway and control API readiness | Connect, Insights, Lab (Phases 3, 5, 6) |
| `postgres` | Holds only `alembic_version` | Product tables from SPEC.md section 12, added by the phase that uses each |
| `redis` | Running and health-checked, **not used yet** | Policy cache, rate limits, circuit state (Phases 2 and 4) |
| `worker`, `local-llm` | Not present | Added when a phase gives them work |

The data plane and the control plane are already separate processes. The web
app is a client of both services over the internal network and never calls
them from the browser. The gateway does not depend on the database.

## Where decisions are recorded

Significant choices, and the reasoning behind them, are in
[`docs/adr/`](../adr/). Start with
[ADR 0001](../adr/0001-repository-layout.md).
