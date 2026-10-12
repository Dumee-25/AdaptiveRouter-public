# ADR 0006: Compose topology and local ports

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 17.1 lists `web`, `gateway`, `control-api`, `worker`,
`postgres`, `redis`, `mock-llm` and an optional `local-llm`. The Phase 0 gate is
that `docker compose up` starts a healthy stack. Ports must be published on
127.0.0.1 only.

## Decision

- **Services:** `web`, `gateway`, `control-api`, `postgres`, `redis` and
  `mock-llm`, each with a health check, plus a one-shot `migrate` job.
  `worker` and `local-llm` are not defined: nothing in Phase 0 gives them work.
- **Health checks** use `/health/ready` for the gateway and control API, so
  `depends_on: service_healthy` means "can serve". Images without curl use a
  one-line `python -c` or `node -e` probe.
- **Migrations** run in `migrate` (`alembic upgrade head`) using the control
  API image. `control-api` waits for it with `service_completed_successfully`
  and its readiness fails if the schema is not at head (ADR 0007).
- **Ports** bind to `127.0.0.1` only. Host ports are deliberately offset from
  the usual ones (web 13000, gateway 18080, control API 18081, mock-llm 18090,
  Postgres 15432, Redis 16379). On the development machine 3000, 8080 and 5432
  were already in use, and a default that collides makes the first
  `docker compose up` fail. Each is overridable through `.env`. Inside the
  network the services keep their usual ports.
- **Images** are pinned to patch versions. Postgres uses the Debian variant
  (`18.6-trixie`, glibc locale and collation behaviour matches hosted
  Postgres) and mounts `/var/lib/postgresql`, the PostgreSQL 18 layout. Redis
  runs without persistence because it holds only derived state.
- **Hardening for the three Python services and the web app:** non-root user,
  `cap_drop: [ALL]`, `no-new-privileges`, `--no-server-header`, memory limits.
- **Credentials** default to clearly named development-only values so the stack
  starts without a `.env`; `.env.example` documents the overrides.

## Consequences

- A developer with a local Postgres can run the stack alongside it.
- The documented URLs differ from the section 17.2 example values.
- Adding `worker` and `local-llm` later is additive.
