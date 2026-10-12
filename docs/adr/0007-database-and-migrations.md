# ADR 0007: Database access and migrations

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 3.3 requires PostgreSQL, SQLAlchemy 2 and Alembic, with no
runtime schema auto-creation. Phase 0 must wire Alembic with a baseline
migration and must not create the product tables from section 12.

## Decision

- **SQLAlchemy 2 with psycopg 3, synchronous.** The control plane is not the
  throughput-critical path, FastAPI runs `def` endpoints in a threadpool, and a
  single engine type is shared with Alembic. The gateway will need async
  database access for key and policy lookups; that is decided in Phase 1.
- **Alembic** lives in `services/control_api` (`alembic.ini`, `migrations/`).
  The URL is never in the ini file; `env.py` reads `DATABASE_URL` through the
  application settings.
- **The baseline revision (`0001`) is empty.** It makes the toolchain real:
  `alembic_version` is created and the head is tracked. Product tables arrive
  with the phase that uses them, each in its own revision.
- **The application never creates tables.** `Base.metadata` carries a naming
  convention so generated constraints are deterministic.
- **Readiness requires the schema to be at head.** `/health/ready` reports a
  `database` and a `migrations` check, so a control API started against an
  unmigrated database is "not ready" instead of failing on the first query.
- **The readiness probe has a hard deadline (2.5 s).** libpq's connect timeout
  does not cover DNS resolution, and a stopped database host measured about 4 s
  without a deadline. The probe runs in a small worker pool and returns
  `database: failed` when it misses the deadline.

## Consequences

- Schema changes are always a reviewed migration. Tests check there is a
  single head and that the migration renders as offline SQL; the Postgres path
  is exercised by the Compose smoke test.
- Readiness unit tests run against SQLite and need no server.
