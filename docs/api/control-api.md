# Control API (Phase 4)

The management plane: sign-in, organizations and their members, projects, provider
accounts, deployments, model aliases, virtual keys, routing policies and the audit log.
This is the contract as built; the machine-readable version is
[`packages/schemas/openapi/control-api.openapi.json`](../../packages/schemas/openapi/control-api.openapi.json).
Locally it listens on `http://127.0.0.1:18081`.

It is for people and for the console, not for applications. A gateway virtual key is not
accepted here at all: applications call the [gateway](gateway.md). The browser does not
call it either; the console's web server does ([ADR 0021](../adr/0021-web-console-server-side-only.md)).
Where its routes differ from the list in SPEC.md 11.1 (policies are project-scoped, a key
is revoked with `DELETE`, the audit log is per organization), see
[ADR 0022](../adr/0022-management-api-routes-versus-the-spec.md).

## Signing in

```bash
curl -s -c jar.txt http://127.0.0.1:18081/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@tenax.local","password":"tenax-dev-only-admin-password"}'
```

```json
{ "user": { "id": "...", "email": "admin@tenax.local", "display_name": null },
  "csrf_token": "...", "expires_at": "2026-10-17T22:00:00Z" }
```

The response sets the `tenax_session` cookie (`HttpOnly`, `SameSite=Lax`, `Secure`
everywhere but development). Reads need only the cookie. **Every change made with the
cookie must also send `x-csrf-token`** (the value from sign-in, or from `GET /me`), and
if it carries an `Origin` header it must be one of the control API's `WEB_ORIGINS`:

```bash
curl -s -b jar.txt http://127.0.0.1:18081/api/v1/projects/$PROJECT/keys \
  -H "x-csrf-token: $CSRF" -H "Content-Type: application/json" \
  -d '{"name":"ci"}'
```

| Endpoint | Notes |
|---|---|
| `POST /api/v1/auth/signup` | `{email, password, display_name?}`. `403` unless sign-up is enabled (`SIGNUP_ENABLED`; on by default in development only). Passwords are at least 12 characters |
| `POST /api/v1/auth/login` | `401` for any wrong e-mail, wrong password or disabled account (the same answer, in the same time). `429` with `Retry-After` for a locked account |
| `POST /api/v1/auth/logout` | Revokes the session (`204`) |
| `GET /api/v1/me` | The user, a fresh `csrf_token`, and each membership with its role and its `permissions` |

## Conventions

**Errors** are one envelope on both planes. `request_id` matches the `x-tenax-request-id`
response header.

```json
{ "error": { "code": "FORBIDDEN", "message": "Your role does not permit this.",
             "request_id": "req_...", "retryable": false } }
```

| Code | HTTP | Retryable | When |
|---|---|---|---|
| `UNAUTHORIZED` | 401 | no | Not signed in, or the session expired or was revoked |
| `FORBIDDEN` | 403 | no | The role lacks the permission, or the CSRF token or `Origin` check failed. Said only to members of the organization |
| `NOT_FOUND` | 404 | no | No such resource **or it belongs to an organization you are not in** |
| `INVALID_REQUEST` | 400 (413 for a body that is too large) | no | A missing, mistyped or unknown field (request bodies reject unknown fields) or a bad value. The message names fields and constraints, never the value sent |
| `CONFLICT` | 409 | no | A name is taken, a resource is still in use (a provider with deployments, a deployment an alias uses), or the state does not allow it |
| `RATE_LIMITED` | 429 | yes | A locked account |
| `UNAVAILABLE` | 503 | yes | A dependency could not be asked (the gateway, for verification) |
| `INTERNAL_ERROR` | 500 | no | Unexpected. The message is generic |

**Tenancy.** The organization of a request is the one that owns the resource it names, and
you must be a member. A resource of another organization is `404`, exactly as if it did not
exist, so identifiers cannot be probed. Lists contain only what you may see.

**Pagination.** Lists take `limit` (1 to 100, default 50) and `offset`, and return
`{data, limit, offset, total}`.

**Secrets are write-only.** A provider `secret` is accepted, sealed and never returned. A
virtual key's `secret` is returned **once**, in the response that creates or rotates it,
and only its prefix is ever listed. See [credentials](../operations/credentials.md).

## Roles and permissions

Roles are per organization ([ADR 0018](../adr/0018-identity-sessions-and-roles.md)).
`GET /me` reports the permissions of each membership.

| Permission | owner | admin | engineer | analyst | viewer |
|---|:-:|:-:|:-:|:-:|:-:|
| `org.read`, `projects.read`, `deployments.read` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `policies.read`, `budgets.read` | ✓ | ✓ | ✓ | ✓ | |
| `members.read`, `providers.read`, `keys.read` | ✓ | ✓ | ✓ | | |
| `keys.create`, `policies.validate` | ✓ | ✓ | ✓ | | |
| `projects.create`, `providers.manage`, `deployments.manage`, `aliases.manage`, `keys.revoke`, `policies.publish`, `members.manage`, `audit.read`, `budgets.manage`, `limits.manage` | ✓ | ✓ | | | |
| `org.manage` | ✓ | | | | |

An administrator may add, change or remove only engineers, analysts and viewers, so an
administrator cannot promote themselves or a peer, nor touch an owner.

## Endpoints

Paths are under `/api/v1`. "Needs" is the permission checked on the owning organization.

**Organizations and members**

| | | Needs |
|---|---|---|
| `GET /organizations` | Those you belong to | (membership) |
| `POST /organizations` | Create one; you become its owner | any signed-in user |
| `GET /organizations/{org_id}` | One organization and your role | `org.read` |
| `GET /organizations/{org_id}/members` | The team | `members.read` |
| `POST /organizations/{org_id}/members` | Add an **existing** account by e-mail, with a role | `members.manage` |
| `PATCH /organizations/{org_id}/members/{user_id}` | Change a role | `members.manage` |
| `DELETE /organizations/{org_id}/members/{user_id}` | Remove a member | `members.manage` |
| `GET /organizations/{org_id}/audit-events` | The audit log, newest first. Filters: `project_id`, `event_prefix` | `audit.read` |

**Projects**

| | | Needs |
|---|---|---|
| `GET /projects` | Projects of your organizations (`organization_id` narrows) | `projects.read` |
| `POST /projects` | `{organization_id, name, environment?, task_classes?}`. `environment` is `development` (the default), `staging` or `production`; `general` is always among the task classes | `projects.create` |
| `GET /projects/{project_id}` | One project | `projects.read` |

**Provider accounts** ([credentials](../operations/credentials.md))

| | | Needs |
|---|---|---|
| `GET /providers`, `GET /providers/{id}` | Accounts: name, vendor, address, status, last verified, last four of the key | `providers.read` |
| `POST /providers` | `{organization_id, name, vendor, base_url, provider_type?, secret?}`. `provider_type` is `openai_compatible` (the default) or `anthropic` (the native Messages API). The address must be on the operator's allowlist. Starts `pending` | `providers.manage` |
| `PATCH /providers/{id}` | Rename, disable (`disabled`) or ask to be verified again (`pending`) | `providers.manage` |
| `POST /providers/{id}/rotate-credential` | `{secret}`: replace the credential; used from the next request | `providers.manage` |
| `POST /providers/{id}/test` | Verify through the gateway. `{ok, status, latency_ms, error_code, checked_at}`; `503` if the gateway cannot be asked; `409` for a disabled account | `providers.manage` |
| `DELETE /providers/{id}` | Delete the account and its credential. `409` while a deployment uses it | `providers.manage` |

**Deployments** ([ADR 0019](../adr/0019-catalog-in-the-database.md))

| | | Needs |
|---|---|---|
| `GET /deployments`, `GET /deployments/{id}` | Model, capabilities (declared), limits, region, current price, priors, last health | `deployments.read` |
| `POST /deployments` | Register a model on one of the organization's accounts | `deployments.manage` |
| `PATCH /deployments/{id}` | Changing the model, capabilities or limits makes a new capability version (earlier quality results go stale). A new rate card applies from today and the history is kept. `max_concurrency` (calls in flight at once across every gateway; `null` is the gateway's default ceiling) and `rate_limit_rpm` (the provider's limit, if known) are operational and make no new version | `deployments.manage` |
| `DELETE /deployments/{id}` | `409` while an alias uses it. Removes its prices, capability history, health samples and quality results | `deployments.manage` |
| `GET /deployments/{id}/health` | Recent verification samples, newest first | `deployments.read` |

**Aliases** (a project's names for deployments)

| | | Needs |
|---|---|---|
| `GET /projects/{project_id}/aliases` | Aliases and their deployments in priority order | `deployments.read` |
| `PUT /projects/{project_id}/aliases/{alias}` | Create or replace: `{deployments: [{deployment_id, priority?}]}`. Deployments must belong to the project's organization | `aliases.manage` |
| `DELETE /projects/{project_id}/aliases/{alias}` | Remove it | `aliases.manage` |

**Virtual keys**

| | | Needs |
|---|---|---|
| `GET /projects/{project_id}/keys` | `key_prefix`, name, scope, status (`active`, `expired`, `revoked`), expiry, last used. Never the key | `keys.read` |
| `POST /projects/{project_id}/keys` | `{name, scopes?, expires_at?}`. The key is in the response **once** | `keys.create` |
| `POST /projects/{project_id}/keys/{key_id}/rotate` | A new key; the old one works for `grace_seconds` (default 3600, `0` revokes it now) | `keys.revoke` |
| `DELETE /projects/{project_id}/keys/{key_id}` | Revoke (effective on the next request) | `keys.revoke` |
| `PUT /projects/{project_id}/keys/{key_id}/limits` | `{rate_limit_rpm, rate_limit_tpm, max_concurrent_requests}`, each a positive integer or `null` for none; replaces all three, from the key's next request. A rotation keeps them; `409` for a revoked key | `limits.manage` |

Every key in a list carries its `limits`.

**Budgets** ([ADR 0025](../adr/0025-budgets-and-metering-in-postgresql.md))

| | | Needs |
|---|---|---|
| `GET /projects/{project_id}/budgets` | The project's budgets (at most one `daily`, one `monthly`) with the current period: `spent_usd` (of which `uncertain_usd` was charged at an upper bound because no usage was reported), `reserved_usd` (held by requests in progress), `remaining_usd`, `used_percent`, `alert_reached`, `exhausted`, `resets_at` (00:00 UTC) | `budgets.read` |
| `POST /projects/{project_id}/budgets` | `{period, limit_usd, limit_mode?, alert_threshold_percent?}`; `limit_mode` is `hard` (the default: refuse what would not fit) or `soft` (report only). USD only. `409` if the project has a budget for that period. Counts what was already spent in the current period | `budgets.manage` |
| `PATCH /projects/{project_id}/budgets/{budget_id}` | `{limit_usd?, limit_mode?, alert_threshold_percent?}`; the period cannot change | `budgets.manage` |
| `DELETE /projects/{project_id}/budgets/{budget_id}` | The spend stays recorded; it is no longer limited | `budgets.manage` |

**Routing policies** ([routing policies](../operations/routing-policies.md))

| | | Needs |
|---|---|---|
| `GET /projects/{project_id}/policies`, `.../policies/{name}`, `.../policies/{name}/versions/{n}` | What exists, what is in force, a version's document | `policies.read` |
| `POST /projects/{project_id}/policies/validate` | Check a document against the schema, the project's catalog and its evidence. Stores nothing | `policies.validate` |
| `POST /projects/{project_id}/policies` | Publish `{document}` as the next immutable version; an identical document adds nothing | `policies.publish` |
| `POST .../policies/{name}/versions/{n}/activate`, `POST .../policies/{name}/rollback` | Move the pointer that new requests use | `policies.publish` |
| `PUT /projects/{project_id}/default-policy` | The policy `tenax/auto` routes under | `policies.publish` |
| `PUT` / `DELETE /projects/{project_id}/shadow-policy` | Choose, or stop, the version observe mode evaluates | `policies.publish` |

**Health**

`GET /health/live` and `GET /health/ready` (the database is reachable and migrated to head).

## The audit log

Changes are recorded in the same transaction as the change, with who did it and to what,
holding identifiers and versions and never secrets or content. Events:
`organization.created`, `project.created`, `member.added`, `member.role_changed`,
`member.removed`, `provider.created`, `provider.updated`, `provider.credential_rotated`,
`provider.verified`, `provider.verification_failed`, `provider.deleted`,
`deployment.created`, `deployment.updated`, `deployment.deleted`, `alias.created`,
`alias.updated`, `alias.deleted`, `key.created`, `key.rotated`, `key.revoked`,
`policy.published`, `policy.activated`, `policy.default_set`, `policy.shadow_set`,
`policy.shadow_cleared`, `key.limits_updated`, `budget.created`, `budget.updated`,
`budget.deleted` and `auth.locked`.

## Not in this phase

Usage, spend, traces and analytics endpoints (Insights, Phase 5: the gateway records every
request, attempt, usage and cost from Phase 4, and the budget list shows the current
period, but there is no usage-metering endpoint yet), organization- and key-level budgets,
evaluation and benchmark endpoints (Lab, Phase 6), e-mail invitations, password reset, SSO and API tokens for automation. A script can sign in as an ordinary account and
send the CSRF token, as above; there is no machine credential for this API yet.
