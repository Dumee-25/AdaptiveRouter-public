# Threat model and security checks

The review SPEC.md 13.5 asks for before a real pilot, as of Phase 7. For each threat:
what stops it, where that is tested, and what is left. Phase 8 added the rows on live shadow
and canaries. It is an engineering review, not a
certification: Tenax claims no SOC 2, GDPR or other compliance (SPEC.md 13.5).

## What is protected

| Asset | Where it lives | Who can read it |
|---|---|---|
| Provider API keys | `provider_accounts.secret_sealed`, sealed to an X25519 key (ADR 0017) | Only the gateway, for the one call that uses it |
| Evaluation items (Lab) | Sealed to a separate key (ADR 0031) | Only the lab-worker |
| Virtual keys | SHA-256 of 256 random bits; the key is shown once | Nobody (prefix only) |
| Passwords, session tokens | Argon2id hash; SHA-256 of the session token | Nobody |
| Request metadata | PostgreSQL, per organization and project | That organization's members, by role |
| Prompts and responses | **Not stored, not logged** | |
| The private keys, internal token, database and Redis passwords | The operator's secret store, mounted as files (ADR 0035) | The one service that needs each |

## Trust boundaries

```text
 application ──HTTPS──> [TLS proxy] ──> gateway :8080 ──> PostgreSQL (as tenax_gateway)
 browser ─────HTTPS──> [TLS proxy] ──> web :3000 ──> control API :8081 ──> PostgreSQL (as tenax)
                                                      control API ──> gateway :9090 (/internal, token)
                                       lab-worker ──> gateway :9090 (/internal, token)
                                       gateway ──> allow-listed upstream hosts only
```

Only the proxy is published. The control API, the gateway's internal port, PostgreSQL and
Redis are on a private network (the staging stack makes the backend network `internal`,
ADR 0040).

## Threats (SPEC.md 13.4) and controls

| Threat | Control | Tested in | Left over |
|---|---|---|---|
| Stolen virtual key | Project-bound keys, scopes, expiry, revocation and rotation with grace, per-key rate, token and concurrency limits, hard budgets | `test_keys_api`, `test_auth`, `test_resilience`, smoke (Phase 4) | No automatic anomaly alert; Insights by key and the [alerts](runbooks.md#alerts) are manual |
| Cross-tenant access and ID enumeration | Organization derived from the resource, membership checked; a non-member gets `404`; composite foreign keys; the gateway reads only the key's project | `test_tenant_isolation`, `test_routing_store`, cross-tenant cases in every API test file, smoke (Phase 3) | No row-level security in PostgreSQL; isolation is in the application and its tests |
| SSRF through provider endpoints | Operator allowlist of hosts (empty permits none); metadata, link-local, multicast and unspecified addresses refused even if listed; numeric and IPv4-mapped spellings refused; no user-info, query or fragment; redirects not followed; a caller cannot name a URL or steer by header | `test_egress` (the SSRF harness), gateway `test_security`, `test_internal_probe` | Host names are not resolved and checked against private ranges (DNS rebinding of an allow-listed name); allow-list only hosts you trust and add a network egress policy in production |
| Unbounded spend | Per-request cost cap, project hard budgets with atomic reservations in PostgreSQL, key and deployment limits, retries within the budget | `test_ledger`, `test_resilience`, `test_budgets_and_limits_api`, smoke (concurrent reservations) | Upstream prices are the operator's rate card; a wrong card is a wrong budget |
| Application content sent to a model its policy did not choose (live shadow) | Off unless the operator lists hosts and an owner or administrator approves it, with two confirmations, a sample, a daily limit and an end date; the policy in force must accept the deployment for that request; nothing of either answer is stored | `test_live_shadow` (gateway and control API), smoke (Phase 8) | Within an approval, requests are sampled whatever they contain: do not approve it for a project whose content may not go to every deployment its policy allows |
| A canary used to get round a constraint, or left unwatched | A candidate may not loosen a hard constraint; guardrails roll it back; the gateway stops serving it after two minutes without a check; start, change and end are audited | `test_canary`, `test_canaries`, smoke (Phase 8) | Guardrails see failures, latency and cost, not a worse answer |
| Routing policy injection | Strict schema, unknown fields rejected; no expressions, code or SQL in a policy; values bounded | `adaptive_router` tests, `test_policies_api` | |
| Resource exhaustion | Body size limit, strict schemas, timeouts (`connect < first byte <= deadline`), concurrency limits, bounded queues, per-address sign-in and sign-up limits, graceful shutdown | `test_body_limit`, `test_auth_hardening`, `tasks.py load` | No global per-IP limit on the gateway's public port; put the proxy's or a WAF's in front for an open network |
| Secret leakage | Credentials opened in one place and kept nowhere; never in a response, log, error, audit event or metric; secrets from files, not the environment | gateway and control API `test_security`, `test_credentials`, `test_chat_completions`, `test_audit_coverage`, `tasks.py scan` (gitleaks), staging check (no secret in a container's environment) | The private keys are files, not a KMS (ADR 0038) |
| Malicious provider response | Parsed with strict models, bounded buffers, errors mapped to a fixed vocabulary, upstream bodies never relayed in errors | adapter contract tests (`mock-malformed`, interrupted streams) | |
| Prompt injection | Bodies are opaque data; Tenax executes nothing from them; the Lab scorer compares strings | | Applications remain responsible for what their model does |
| Misleading observability | Unknown cost or quality labelled as such; synthetic data labelled; estimates marked | Insights and Lab tests | |
| Browser attacks on the console | Server-side only (the browser never calls a backend), `HttpOnly` `SameSite` session cookie, CSRF token and `Origin` check on every change, CSP and other headers | `test_auth_api`, `test_identity_units`, `auth-routes.test.ts`, `security-headers.test.ts`, staging check (cross-site sign-in refused) | CSP allows inline scripts (ADR 0037) |
| Account takeover | Argon2id, lockout after failures, per-address limits, idle and absolute session expiry, password change ends other sessions, operator CLI for recovery | `test_auth_hardening`, `test_admin_cli` | No MFA or SSO; no e-mail channel (ADR 0036) |
| A compromised gateway | Its database role reads the catalog and writes the ledger, nothing else: no `users`, `sessions`, `audit_events`, no policy edits, no DDL | `test_database_grants`, `test_db_roles`, smoke and staging (grants checked on PostgreSQL) | It holds the credential private key by design |
| A compromised control API | Holds public keys only: can replace a credential, cannot read one | `test_credentials`, `test_connect_api` | It is an administrator of every organization; protect it like one |

## SPEC.md 13.5 checklist

| Check | Status | Evidence |
|---|---|---|
| Threat model review | Done | This document |
| Dependency scanning | Done | `tasks.py scan`: pip-audit over every locked Python project, `npm audit` of the web app and the TypeScript example; a CI job. Its first run found advisories in `cryptography` 47 and `opentelemetry-api` 1.45, both upgraded |
| Secret scanning | Done | `tasks.py scan`: gitleaks over the committed tree, with only the published development placeholders allowed (`.gitleaks.toml`); CI |
| TLS configuration | Done for staging | Caddy terminates TLS 1.2+ with HSTS; `tasks.py staging check` verifies the certificate chain, refuses plain HTTP and checks the headers. Production certificates are the operator's (ACME or their own) |
| CSRF/CORS rules | Done | No CORS headers on either API (`test_security`); CSRF token and `Origin` check on every cookie-authenticated change |
| Auth/session test suite | Done | `test_auth_api`, `test_auth_hardening`, `test_identity_units`, `test_admin_cli`, `auth-routes.test.ts` |
| Virtual-key rotation | Done | `POST .../keys/{id}/rotate` with a grace period; `test_keys_api` |
| Redaction tests | Done | gateway and control API `test_security`, `test_chat_completions`, `test_credentials`, `test_audit_coverage` |
| SSRF harness | Done | `packages/tenax_security/tests/test_egress.py` |
| Load-abuse limits | Done | Key and deployment limits, sign-in and sign-up limits per address, body limits; [load tests](load-tests.md) |
| Backup/restore drill | Done | `tasks.py restore-drill` ([backups](backups.md)) |
| Tenant-isolation negative tests | Done | `test_tenant_isolation` and the cross-tenant cases in each API's tests; smoke (Phase 3) |
