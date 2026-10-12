# ADR 0001: Repository layout, one uv project per Python service

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 3.4 lays out `apps/web`, `services/gateway/app/`,
`services/control_api/app/` and a `packages/` directory. The repository root is
the project root; there is no nested `tenax/` folder.

## Decision

- Follow section 3.4 with the repository root as the project root.
- Each Python service is its own uv project: its own `pyproject.toml`,
  `uv.lock`, virtual environment and Dockerfile. It is **not** a uv workspace.
  Section 3.4 names every service package `app`, and two top-level `app`
  packages cannot be installed into one shared environment.
- `services/mock_llm` is added although section 3.4 does not list it; section
  17.1 lists `mock-llm` as a Compose service.
- OpenAPI baselines live in `packages/schemas/openapi/` (ADR 0008).
- Directories for things that do not exist yet (`worker`, `infra`, `packages/sdk-*`,
  `docs/security`, ...) are not created. SPEC.md section 11.1: nothing exists
  unless it works.

## Consequences

- Three lockfiles and three virtual environments; the task runner loops over
  services (ADR 0004).
- Docker build contexts are the service directories, so an image contains only
  what that service needs.
- There is no shared Python package. The services share no code in Phase 0.
  Revisit when the gateway and control API need common models (Phases 1 to 3).
