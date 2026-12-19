# ADR 0032: A least-privilege database role for the gateway

- Status: Accepted
- Date: 2026-12-12

## Context

Until Phase 7 the gateway connected to PostgreSQL as the same role as the control API and
the migrate job: the database owner, able to read password hashes, sessions and the audit
log, and to alter or drop any table. The gateway is the internet-facing process with the
largest attack surface (it parses every inference request), so a bug in it would have
reached everything. SPEC.md 13.5 lists "isolate data-plane and control-plane credentials"
among the mitigations.

## Decision

- Migration `0010` creates a role `tenax_gateway` (`NOLOGIN`, if it does not exist) and
  grants it exactly what the gateway's code touches, and nothing else:
  - `SELECT` on the tables it reads to route: organizations, projects, policies and their
    versions, evaluation sets and quality results, provider accounts, deployments,
    capability profiles, rate cards, aliases, budget accounts;
  - `SELECT, INSERT` on what it appends: routing and shadow decisions, upstream attempts,
    usage and cost observations;
  - `SELECT, INSERT, UPDATE` on what it updates: inference requests, budget periods and
    reservations, output-token statistics;
  - `SELECT` and a column grant `UPDATE (last_used_at)` on virtual keys.
  No `DELETE` anywhere, no DDL, and nothing on users, sessions, memberships, the audit
  log, evaluation items (sealed content), sign-in throttling or deployment health.
- The migrate job then runs `python -m app.db_roles`, which gives the role `LOGIN` and a
  password from `GATEWAY_DATABASE_PASSWORD` (a file in staging). The password is sent as a
  SCRAM-SHA-256 verifier computed on the client, so the clear text never reaches the
  server's statement log. Without the setting the role stays `NOLOGIN`, and a deployment
  that forgets it fails closed at the gateway's readiness check instead of silently using
  the owner.
- The role is created by a migration, not by an operator's script, so every environment
  that is at head has it, and the grant list is reviewed with the schema. A test in the
  gateway (`tests/test_database_grants.py`) fails if the gateway's table definitions name
  a table the migration does not grant, or grant it twice; the offline PostgreSQL render
  in the control API's `test_migrations.py` checks that none of the private tables is
  granted. The smoke test signs in as `tenax_gateway` and checks that it cannot read
  `users` or `audit_events`.
- Compose gives the gateway `tenax_gateway`; the control API, migrate and seed jobs and
  the Lab worker keep the owner role.

## Consequences

- A new table the gateway needs is a migration that grants it, in the same change. The
  grants test makes forgetting it a test failure rather than a production 500.
- `ALTER DEFAULT PRIVILEGES` is deliberately not used: a table is granted by name, so a
  future table is private until someone decides otherwise.
- The control API still runs as the owner. Splitting it (a migration role that owns the
  schema and a runtime role without DDL) is the next step and is recorded in the pilot
  envelope as not done.
- Row-level security is not used: tenant isolation stays in the application, with
  composite foreign keys (ADR 0018).
