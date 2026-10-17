# ADR 0010: Virtual API keys and authentication

- Status: Accepted
- Date: 2026-10-12

## Context

Phase 1 needs a project-bound virtual key on the hot path (SPEC.md section 19).
The management UI that issues keys arrives in Phase 3, so something has to
create them now, and the gateway has to check them on every request.

## Decision

- **Schema.** Migration `0002` adds `organizations`, `projects` and
  `virtual_api_keys` to the control API's schema (it owns every migration).
  Every row carries `org_id` and `project_id`, and a composite foreign key makes
  it impossible for a key to point at another organization's project. Only a
  SHA-256 hash and a 12-character prefix are stored; the key is shown once.
- **Key format.** `tx_<live|test>_<32 to 128 URL-safe characters>`. Keys are long
  random strings, so a plain SHA-256 is enough; a slow password hash would only
  add latency to every request. Both services assert the same hash test vector.
- **Lookup.** The gateway queries PostgreSQL on every request (async SQLAlchemy
  and psycopg 3, minimal table definitions in `app/auth/tables.py`). There is
  **no cache**, so a revoked or expired key stops working immediately
  (SPEC.md section 18.3). If the lookup ever matters for latency, add a cache
  with explicit invalidation, not a TTL.
- **Failure behaviour.** Unknown, revoked and expired keys give the same 401
  message with `WWW-Authenticate: Bearer`. A suspended organization or a key
  without the `inference` scope is 403. If the database cannot be reached the
  request fails closed with a retryable 503.
- **Task class whitelist.** `projects.task_classes` (JSON) holds the classes
  allowed in `tenax/<task-class>`. SPEC.md section 12.1 lists no column for the
  whitelist that sections 5.4 and 9.3 require; this is the smallest fit.
- **Seed.** `python -m app.seed` (the Compose `seed` job) registers one
  synthetic org, project and key. It refuses unless `APP_ENV=development`, uses
  fixed IDs so it is idempotent, and takes the key from `DEV_SEED_API_KEY`, a
  development placeholder. It never prints the key.
  *Extended in Phase 3:* the seed also creates the development organization's
  owner account, provider accounts, deployments, aliases, policies and evidence
  (ADR 0019), and still refuses to run outside development.

## Consequences

- The gateway depends on the control API's schema. The Compose smoke test runs
  the real lookup against the migrated PostgreSQL schema; that is what catches
  the gateway's table definitions drifting.
- *Done in Phase 3:* keys are created, rotated (the old one keeps working for a
  chosen grace period) and revoked through the control API and the console, shown
  once, and carry an expiry and the `inference` scope. The gateway records when a
  key was last used, off the request path (migration `0006`, ADR 0020). Not done:
  rate limits and per-key RPM/TPM limits (Phase 4), and a least-privilege database
  role for the gateway (Phase 7; development uses the one superuser).
