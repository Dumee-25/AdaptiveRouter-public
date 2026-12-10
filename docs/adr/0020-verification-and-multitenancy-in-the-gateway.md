# ADR 0020: Verifying providers through the gateway, and one gateway for many organizations

- Status: Accepted
- Date: 2026-10-17

## Context

Two consequences of ADR 0017 and ADR 0019 need a decision. The control API cannot
open a credential, so it cannot test one, yet SPEC.md 10.4 asks that setting up a
provider "validate credentials with safe minimal request or metadata endpoint". And
the gateway, which until now served one seeded project from a file, has to serve
every organization's requests without one tenant's data, catalog or credential ever
reaching another's.

## Decision

### Verification is the gateway's job, over an internal route

`POST /internal/v1/probe` on the gateway takes `{org_id, provider_account_id}` and
answers `{ok, latency_ms, error_code}`. For that one account the gateway re-applies
the egress allowlist, opens the credential, makes **one request to the provider's
model listing** (`GET /v1/models`, which costs nothing and sends no user content),
and reports a verdict in a fixed vocabulary: `ACCOUNT_NOT_FOUND`,
`ENDPOINT_NOT_ALLOWED`, `CREDENTIAL_UNREADABLE`, `UNSUPPORTED_PROVIDER_TYPE`, or what
the adapter classifies (`UPSTREAM_TIMEOUT`, `UPSTREAM_UNREACHABLE`,
`UPSTREAM_REJECTED_CREDENTIAL`...). Nothing the provider said is returned: no body, no
URL, no header. The control API keeps an error code only if it looks like one
(`^[A-Z][A-Z0-9_]{0,63}$`) and stores anything else as `UPSTREAM_ERROR`.

The control API calls it from `POST /api/v1/providers/{id}/test` and records the
outcome: the account becomes `active` or `failed` (a disabled account stays
disabled and is not probed), `last_verified_at` and a safe `last_error` are set, one
health sample is added per deployment on the account, and `provider.verified` or
`provider.verification_failed` is audited. If the gateway cannot be reached the API
answers `503 UNAVAILABLE` and changes nothing: not being able to ask is not a
failed credential.

**The route is not part of the gateway's public contract.** It exists only when
`INTERNAL_API_TOKEN` (at least 32 characters) is set, requires it as a bearer token
compared in constant time, and is left out of the OpenAPI document. The token is
shared by the control API and the gateway and is never given to the web app or a
browser: a person asks the console, the console asks the control API, the control
API asks the gateway.

### One gateway, many organizations

- **Identity comes from the key.** A virtual key resolves to one organization and
  one project, looked up in the database on every request (ADR 0010).
- **The catalog is that project's.** The snapshot reads the aliases of that
  project and the deployments, accounts, capability profiles and rate cards they
  point at, filtered by `org_id` and `project_id`, with the policy pointers and
  evidence of the same project. There is no code path that lists another
  project's aliases, so a model name that belongs to someone else is
  `404 UNKNOWN_MODEL_ALIAS`, exactly like one that does not exist.
- **The credential is bound to its owner a second time.** Even if a bug joined the
  wrong account to a request, the sealed credential's context is the owning
  organization and account (ADR 0017), so it would fail to open instead of
  authenticating a request to someone else's provider.
- **Sealed, then opened for one call.** The catalog carries the credential still
  sealed; the handler opens it for the deployment about to be called and for no
  other.
- **Last use is recorded off the path.** The gateway writes `last_used_at` on a key
  through the same bounded queue as routing decisions, at most about once a minute
  per key, so it is approximate by design and never makes a request wait or fail.

## Consequences

- Verification proves the credential is accepted and the endpoint reachable. It
  does not prove a particular model is usable or its declared capabilities are
  true; those stay declared (ADR 0019).
- The internal route shares the gateway's port, so the token is the boundary. Keep
  that port off the public internet, or route `/internal` away at the edge. A
  separate listener is a hardening step for Phase 7.
- The gateway still connects to PostgreSQL as the superuser in development. A
  least-privilege role that can read only the tables it needs is Phase 7
  (ADR 0010).
- Verification is a point-in-time sample. Continuous health, circuit breakers and
  rate limits are Phase 4.
