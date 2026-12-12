# Changelog

What changed for applications calling the gateway (`/v1`), for people using the console
and control API (`/api/v1`), and for operators. The API versioning rule is in
[the gateway API](docs/api/gateway.md#versioning): within `v1`, changes are additive.
Nothing is released or tagged yet; entries are by phase.

## Phase 7: hardening and pilot readiness

### Applications (`/v1`)

- No change to the request or response contract.
- Every request that passed authentication and routing now has its routing decision,
  written with its ledger row before any provider is called (ADR 0034).
- A TypeScript example (`examples/typescript`) joins the Python one.

### Console and control API (`/api/v1`)

- `POST /api/v1/auth/password` and the **Your account** page: change your password; your
  other sessions end.
- Sessions also end after `SESSION_IDLE_SECONDS` (2 hours) unused.
- Sign-in and sign-up are limited per client address (`429` with `Retry-After`).
- The console sends a complete Content-Security-Policy and related headers.

### Operators must

- Set `GATEWAY_DATABASE_PASSWORD`: the gateway now connects as `tenax_gateway`, a role the
  migrate job creates and grants (ADR 0032). The gateway's `DATABASE_URL` names that role.
- Point `GATEWAY_INTERNAL_URL` at the gateway's internal port (`http://gateway:9090` in
  Compose) and set the gateway's `INTERNAL_PORT`; `/internal` and `/metrics` are no longer
  on the public port (ADR 0033).
- If the control API is reachable only from the web server, set `TRUST_CLIENT_IP_HEADER`
  so per-address limits see real clients.
- Schedule `python -m app.retention --apply` (ADR 0039) and backups (`tasks.py backup`).

### Added for operators

- `deploy/staging`: a production-like stack behind a TLS proxy, with secrets as files
  (`SECRETS_DIR`, ADR 0035) and `tasks.py staging init|up|check|retention|down`.
- `python -m app.admin_cli`: create people, reset passwords, unlock, disable, end sessions.
- Prometheus metrics on the gateway's internal port.
- `tasks.py backup`, `restore-drill`, `load`, `scan`.
- Runbooks, threat model, onboarding guide, release checklist, pilot operating envelope.

### Known limits

- One gateway process saturates at about 34 requests a second on the development machine;
  the overhead target is not met under concurrent load. The pilot is supported up to 15
  requests a second per process ([load tests](docs/operations/load-tests.md#results)).
- The real-model smoke check (`smoke --local-llm`) was not run for this release.

### Security

- `cryptography` 47 → 50 and `opentelemetry-api` 1.45 → 1.46 for published advisories.
- The egress check refuses numeric and IPv4-mapped spellings of blocked addresses and
  non-ASCII host names.

## Phases 0 to 6

The gateway, AdaptiveRouter, Connect and multitenancy, resilience and governed spend,
Insights and Lab; see the README and ADRs 0001 to 0031.
