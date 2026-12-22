# Control API (Phase 7)

The management plane: sign-in, organizations and their members, projects, provider
accounts, deployments, model aliases, virtual keys, routing policies, budgets, the audit
log, Insights (what the gateway recorded about each request) and Lab (benchmarks,
evaluation sets and runs, the playground).
This is the contract as built; the machine-readable version is
[`packages/schemas/openapi/control-api.openapi.json`](../../packages/schemas/openapi/control-api.openapi.json).
Locally it listens on `http://127.0.0.1:18081`.

It is for people and for the console, not for applications. A gateway virtual key is not
accepted here at all: applications call the [gateway](gateway.md). The browser does not
call it either; the console's web server does ([ADR 0021](../adr/0021-web-console-server-side-only.md)).
Where its routes differ from the list in SPEC.md 11.1 (policies are project-scoped, a key
is revoked with `DELETE`, the audit log is per organization), see
[ADR 0022](../adr/0022-management-api-routes-versus-the-spec.md); for budgets,
[ADR 0027](../adr/0027-budgets-and-limits-routes-versus-the-spec.md); for Insights,
[ADR 0029](../adr/0029-insights-routes-versus-the-spec.md); for Lab,
[ADR 0030](../adr/0030-lab-runs-and-reports.md) and
[ADR 0031](../adr/0031-lab-evaluation-data.md).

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
| `POST /api/v1/auth/signup` | `{email, password, display_name?}`. `403` unless sign-up is enabled (`SIGNUP_ENABLED`; on by default in development only). Passwords are at least 12 characters. `429` with `Retry-After` after `SIGNUP_IP_MAX_ATTEMPTS` (10) sign-ups from one client address in `SIGNUP_IP_WINDOW_SECONDS` (an hour) |
| `POST /api/v1/auth/login` | `401` for any wrong e-mail, wrong password or disabled account (the same answer, in the same time). `429` with `Retry-After` for a locked account (10 failures in a row lock it for 15 minutes), or after `LOGIN_IP_MAX_ATTEMPTS` (30) failures from one client address in `LOGIN_IP_WINDOW_SECONDS` (5 minutes), whatever the accounts |
| `POST /api/v1/auth/password` | `{current_password, new_password}`. Changes your password and ends every **other** session of yours (`{other_sessions_revoked}`). A wrong current password is `403` and counts as a failed sign-in, so guessing it locks the account and ends all its sessions. Audited as `auth.password_changed` |
| `POST /api/v1/auth/logout` | Revokes the session (`204`) |
| `GET /api/v1/me` | The user, a fresh `csrf_token`, and each membership with its role and its `permissions` |

A session ends at its expiry (`SESSION_TTL_SECONDS`, 12 hours) or after
`SESSION_IDLE_SECONDS` (2 hours) without a request, whichever comes first.

**Whose address?** The control API only ever sees the console's web server, which relays
the browser's address in `x-tenax-client-ip`. The API believes that header only when
`TRUST_CLIENT_IP_HEADER=true`, which is safe only where nothing but the web server can
reach the API; otherwise it uses the connection's peer. IPv6 clients count per `/64`. The
address is stored only as a SHA-256, and only for the length of its window
([ADR 0036](../adr/0036-account-security-without-an-e-mail-channel.md)).

**No e-mail, so no reset link.** Tenax sends no e-mail: there are no invitations, password
reset links or address verification. An operator with database access does those
things with `python -m app.admin_cli` (`create-user`, `add-member`, `reset-password`,
`disable`, `enable`, `unlock`, `revoke-sessions`, `list-users`; see
[the accounts runbook](../operations/runbooks.md#an-account-is-locked-lost-or-compromised)).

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
| `org.read`, `projects.read`, `deployments.read`, `insights.read` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `policies.read`, `budgets.read`, `spend.read`, `traces.read` | ✓ | ✓ | ✓ | ✓ | |
| `members.read`, `providers.read`, `keys.read` | ✓ | ✓ | ✓ | | |
| `keys.create`, `policies.validate` | ✓ | ✓ | ✓ | | |
| `projects.create`, `providers.manage`, `deployments.manage`, `aliases.manage`, `keys.revoke`, `policies.publish`, `members.manage`, `audit.read`, `budgets.manage`, `limits.manage` | ✓ | ✓ | | | |
| `org.manage` | ✓ | | | | |
| `lab.read` | ✓ | ✓ | ✓ | ✓ | |
| `lab.run` | ✓ | ✓ | ✓ | | |
| `lab.run_live`, `evaluations.manage`, `shadow.run_live` | ✓ | ✓ | | | |

An administrator may add, change or remove only engineers, analysts and viewers, so an
administrator cannot promote themselves or a peer, nor touch an owner.

`insights.read` is aggregate traffic, latency and errors; `spend.read` is cost, tokens and
cost estimates; `traces.read` is individual requests. A viewer sees how much traffic there
was and how it went, not what it cost or what any one request did
([ADR 0028](../adr/0028-insights-read-model.md)).

`lab.run` starts simulated and replayed benchmarks, which call no model, and uses the
playground, which calls one deployment on the Lab list once per press. Anything that calls
models in bulk and so can cost money (a live benchmark, an evaluation run) needs
`lab.run_live` or `evaluations.manage`, `confirm_billable: true` and a spending limit.
`shadow.run_live` approves live shadow calls, which can cost money and send copies of
application requests to another model.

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
| `POST /providers/{id}/rotate-credential` | `{secret}`: replace the credential; the gateway uses it within its catalog cache time (2 s by default) | `providers.manage` |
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
| `PUT` / `DELETE /projects/{project_id}/shadow-policy` | Choose, or stop, the version observe mode evaluates. Either ends a live shadow approval for another version | `policies.publish` |

**Canaries** ([ADR 0047](../adr/0047-policy-canaries.md))

A canary serves a share of a policy's requests under another of its published versions.

| | | Needs |
|---|---|---|
| `POST /projects/{project_id}/policies/{name}/canaries` | `{candidate_version, percent, guardrails?}`. `percent` is 1 to 50. `guardrails` are `min_samples` (50, at least 10), `max_failure_rate_increase` (0.02), `max_latency_p95_ratio` (1.5, or `null`) and `max_mean_cost_ratio` (2, or `null`). `400` if the candidate loosens a hard constraint of the active version (the message names it); `409` if a canary is already running, the policy has no active version, or the candidate is the active version | `policies.publish` |
| `GET /projects/{project_id}/policies/{name}/canaries` | The policy's canaries, newest first | `policies.read` |
| `GET /projects/{project_id}/canaries/{canary_id}` | One canary with its `comparison`: per arm, finished requests, failures, p50/p95 and mean cost (`null` without `spend.read`), the difference in failure rate with its 95% interval, `state` (`collecting`, `within_guardrails`, `breached`) and what is breached. Computed from the ledger while it runs, and as of its end afterwards. `candidate_served` says whether the gateway is sending the candidate its share now | `policies.read` |
| `PATCH /projects/{project_id}/canaries/{canary_id}` | `{percent}`. Starts a new stage: only requests from then on are compared | `policies.publish` |
| `POST /projects/{project_id}/canaries/{canary_id}/promote` | `{accept_insufficient_evidence?}`. Makes the candidate the active version. `409` on a breached guardrail, or below `min_samples` unless accepted | `policies.publish` |
| `POST /projects/{project_id}/canaries/{canary_id}/stop` | Ends it; the active version stays | `policies.publish` |

**Live shadow** ([ADR 0048](../adr/0048-live-shadow-calls.md))

| | | Needs |
|---|---|---|
| `GET /projects/{project_id}/live-shadow` | The shadow version an approval would be for, the approval in force, and today's calls and spend (`null` without `spend.read`) | `policies.read` |
| `PUT /projects/{project_id}/live-shadow` | `{sample_percent, daily_limit_usd, expires_in_days, confirm_billable, confirm_content_sharing}`. 1 to 50 percent, 1 to 30 days, both confirmations `true`. For the current shadow version; `409` without one | `shadow.run_live` |
| `DELETE /projects/{project_id}/live-shadow` | End it | `shadow.run_live` |

**Insights**

Read-only views of the gateway's records: every governed request, its attempts (skipped
ones included), usage, cost and routing decision. Nothing is cached or rolled up: each
answer is computed from the rows when asked
([ADR 0028](../adr/0028-insights-read-model.md)). No prompt or response content exists to
be shown.

Every view takes a window: `since` (inclusive) and `until` (exclusive), ISO 8601, UTC
assumed when no offset is given. The default is the 24 hours before now; a window is at
most 31 days, and `since` must be earlier than `until`. Requests are placed by when they
started, and their attempts, usage and cost count with them. The organization views also
take `project_id`, which must name a project of that organization (else `404`).

| | | Needs |
|---|---|---|
| `GET /organizations/{org_id}/insights/overview` | Requests by status, streamed, success rate; attempts sent, retries, fallbacks, skipped (by reason) and failed (by error type), and how many requests retried or fell back; request duration and upstream first-byte p50/p95; spend and tokens (`null` without `spend.read`); which aliases served; decision coverage (application requests only: a Lab run keeps its decisions, and a playground call has none); alerts | `insights.read` |
| `GET /organizations/{org_id}/insights/usage` | Spend, tokens, requests and calls by `group_by`: `project` (default), `model` (the deployment called), `provider`, `task_class`, `key` (needs `keys.read`) or `day`, most spend first, paginated, with `totals` over every group. A request that fell back counts under each deployment it called | `spend.read` |
| `GET /organizations/{org_id}/insights/latency` | A series of `bucket` (`hour` or `day`; default hourly up to 48 hours, hourly needs at most 7 days), every bucket of the window including empty ones: requests by status, how many fell back, duration and first-byte p50/p95. Then per deployment: calls, outcomes, success rate, errors and skips by code, first-byte and duration percentiles; and the requests that did not succeed, by status and error code | `insights.read` |
| `GET /projects/{project_id}/insights/observe-mode` | The active and shadow policies, how many shadow decisions were recorded (by shadow version), how often both chose the same alias, the pairs of choices, and (with `spend.read`) the router's estimated cost and latency for both routes, labelled `estimated`, with the methodology. Windowed by when the shadow decision was recorded | `insights.read` |
| `GET /projects/{project_id}/insights/live-shadow` | The served and the shadow route of the same requests, both called: how many samples succeeded, failed or were skipped (by reason), paired differences in failures, latency and cost (`null` without `spend.read`) with 95% intervals, how often the answers were the same text, and the pairs of routes. `shadow_version_id` narrows (default: the current version) | `insights.read` |
| `GET /projects/{project_id}/insights/calibration` | Per deployment a decision chose: reliability, latency and cost (`null` without `spend.read`) as predicted, and as its first call measured them, with 95% intervals. At most the newest 2,000 requests of the window | `insights.read` |
| `GET /organizations/{org_id}/requests` | Request history, newest first: status, error code, task class, the alias, deployment and provider that served, policy version, calls, retries, fallbacks, skips, duration, cost (with `spend.read`; `cost_uncertain` when any part was an upper bound) and whether the decision was recorded. Filters: `project_id`, `key_id` (needs `keys.read`), `status`, `error` (the request's code or any attempt's error type), `task_class`, `provider` (any call), `alias` (that served), `policy` (name, any version), `request_id`, `has_fallback`, `origin` (`api` for applications, `lab` for calls Tenax Lab made, `shadow` for live shadow calls; every summary carries it, and the canary arm if any). `sort` is `started_at`, `duration_ms` or `cost_usd` (needs `spend.read`), `order` `desc` or `asc`. `keys_visible` and `spend_visible` say what the caller's role shows | `traces.read` |
| `GET /requests/{request_id}` | One request (`req_...`, the id in `x-tenax-request-id`): the summary, every attempt with its offset from the start, timings, usage (`reported` or `upper_bound`) and cost (amount, source, `uncertain`, the rate card version), budget reservations, the routing decision with candidates, ranking and margin, and the shadow decision | `traces.read` |
| `GET /requests/{request_id}/attempts` | The attempts alone | `traces.read` |
| `GET /requests/{request_id}/decision` | The decision and shadow decision; `recorded: false` when it was dropped under load | `traces.read` |

Cost is reported as `calculated_usd` (reported usage priced with the deployment's rate
card) plus `upper_bound_usd` (charged because the provider reported no usage; the true cost
is at most this) and their sum `total_usd`. Percentiles are exact nearest-rank over every
row, with the sample count; they are `null` when there are no samples. Alerts are computed
when read, never stored or sent: `BUDGET_EXHAUSTED` and `BUDGET_ALERT` (with
`budgets.read`), `UNCERTAIN_SPEND`, `RESERVATIONS_EXPIRED`, `CIRCUIT_OPEN_SKIPS`,
`DECISIONS_NOT_RECORDED` and `REQUESTS_STUCK`.

**Lab**

Benchmarks compare routing policies on a workload; evaluation runs measure whether a
deployment answers a task class well enough to pass a policy's quality gate. Every run is
a row the `lab-worker` process executes, so creating one answers `202` with the queued run
and nothing runs on the gateway's request path
([ADR 0030](../adr/0030-lab-runs-and-reports.md)). A run's routing snapshot (catalog,
prices, priors and quality evidence) is captured from the gateway when it is created and
stored with it, so reports and reruns use the same inputs.

Every run and every result row carries its label: `simulated` (the router decides,
outcomes are drawn from the deployments' declared priors with a recorded seed; not
measurements), `replayed` (recorded requests of a window decided again under each policy;
an outcome is `measured` only where the policy chose what was served, otherwise
`unknown`, and costs and latencies there are `estimated`) or `live measured` (calls made
through the gateway to deployments on the operator's Lab list, `LAB_LIVE_ALLOWED_HOSTS`).

| | | Needs |
|---|---|---|
| `GET /projects/{project_id}/lab/workloads` | The fixture workloads (all synthetic): name, version, digest, task classes, cases, samples per repetition | `lab.read` |
| `POST /projects/{project_id}/lab/benchmarks` | `{kind, name, workload?, window?, policies, baselines?, seed?, repetitions?, confirm_billable?, max_spend_usd?}`. `kind` is `simulated` or `live` (with `workload: {name, version}`) or `replayed` (with `window: {start, end}`, ended in the past, at most 31 days, with recorded requests). `policies` (1 to 4) are `{name, version?}`; omitted, the active version. `baselines` (up to 4) take the first policy's pool and hard constraints with another strategy: `cheapest`, `fastest`, `priority` or `fixed` (with `alias`). `seed` is recorded (chosen when omitted). `live` also needs `lab.run_live`, `confirm_billable: true` and a `max_spend_usd` at least the run's estimated upper bound; it reaches only deployments on the Lab list, and calls sample by sample with the policies in a seeded order per sample. `503` if the gateway cannot be asked | `lab.run` |
| `GET /projects/{project_id}/lab/benchmarks` | Runs, newest first; `kind` narrows | `lab.read` |
| `GET /lab/benchmarks/{run_id}` | The run, its compared policies and, when finished, its report: workload and digest, seed, repetitions, window, snapshot digest and capture time, deployments with capability versions and rate cards, each policy's version and hard constraints, sample size, and per policy: outcomes, success rate, latency and first-byte p50/p95 (with sample counts), fallback rate, mean attempts, cost (`calculated_usd` and `upper_bound_usd`), quality where scored, what it selected and what served, and with more than one repetition each repetition's success rate and p50/p95 with the range across them; a `comparison` for a live run ([ADR 0049](../adr/0049-showing-that-a-policy-is-better.md): each policy against the first, case by case, with 95% intervals, the exact test, whether the cases were held out, constraints loosened, failures and the check of quality priors; `null` for other kinds); then caveats and the result and decision digests | `lab.read` |
| `GET /lab/benchmarks/{run_id}/results` | Result rows (one per policy and sample), paginated; `policy_key` narrows | `lab.read` |
| `GET /lab/benchmarks/{run_id}/export` | `format=json` (the run, report, policy documents and every row) or `csv` (one row per result, the label first). `409` until the run finished | `lab.read` |
| `POST /lab/benchmarks/{run_id}/rerun` | `{confirm_billable?}`. The same kind, workload or window, policy versions, seed and snapshot, as a new run; a simulated or replayed rerun gives the same `results_digest`. A live rerun needs what a live run needs | `lab.run` |
| `POST /projects/{project_id}/lab/playground` | `{task_class, policy?, alias?, messages, max_tokens?, stream?}`. The router decides among the deployments on the Lab list under the policy (or sends to `alias` under its constraints), the gateway makes the call, and the answer is returned once and not stored. The call is in the request ledger with `origin: lab` | `lab.run` |
| `GET /projects/{project_id}/evaluation-sets` | Sets: name, task class, version, scoring method, `synthetic`, pass bar, minimum samples, item count, content digest, whether the items are still held | `lab.read` |
| `POST /projects/{project_id}/evaluation-sets` | `{name, task_class, scoring_method, synthetic, instructions?, items, pass_bar?, min_samples?, max_output_tokens?}`. `scoring_method` is `exact_match`, `field_match` or `schema_validity`; each item is `{input, expected}` (at most 500). The items are sealed to the worker's key and never returned ([ADR 0031](../adr/0031-lab-evaluation-data.md)). `409` if the name is taken | `evaluations.manage` |
| `GET /evaluation-sets/{set_id}` | The set and its quality results by deployment (version, samples, pass rate, passed, errors, when, which run). Never the items | `lab.read` |
| `PUT /evaluation-sets/{set_id}/items` | `{instructions?, items}`: a new version. Results of earlier versions no longer count for quality gates. `409` while a run is queued or running | `evaluations.manage` |
| `DELETE /evaluation-sets/{set_id}/items` | Delete the items (the results stay). No new run until a new version is uploaded | `evaluations.manage` |
| `POST /evaluation-sets/{set_id}/runs` | `{deployment_ids, confirm_billable: true, max_spend_usd}`. Each deployment must be served by one of the project's aliases, on the Lab list and priced, and the limit at least the estimated upper bound. One run per set at a time (`409`). Each finished deployment records a quality result (source `lab`) that quality gates read from the next request | `evaluations.manage` |
| `GET /evaluation-sets/{set_id}/runs`, `GET /evaluation-runs/{run_id}` | Runs and their summary per deployment: passed, failed, errors, pass rate against the bar, cost | `lab.read` |
| `GET /evaluation-runs/{run_id}/items` | Per item and deployment: outcome (`pass`, `fail`, `error`), error code, request id, duration, cost. Never the input or the answer | `lab.read` |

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
`policy.shadow_cleared`, `canary.started`, `canary.percent_changed`, `canary.promoted`,
`canary.stopped`, `canary.rolled_back`, `live_shadow.approved`, `live_shadow.ended`, `key.limits_updated`, `budget.created`, `budget.updated`,
`budget.deleted`, `auth.locked`, `auth.password_changed`, `lab.benchmark_requested`, `lab.playground_called`,
`lab.evaluation_set_created`, `lab.evaluation_set_versioned`, `lab.evaluation_items_purged`,
`lab.evaluation_run_requested` and `lab.quality_result_recorded`. The operator's account
CLI records `auth.password_reset`, `auth.unlocked`, `auth.sessions_revoked`,
`user.disabled`, `user.enabled` and `member.added` with the actor `cli:<operator>`. A canary
that a guardrail ended has the actor `system:canary-watch`.

## Not in this phase

Rollups of the request records, exports, and alert notifications
([ADR 0029](../adr/0029-insights-routes-versus-the-spec.md); the gateway's Prometheus
metrics are in [the gateway reference](gateway.md#metrics));
organization- and key-level budgets; LLM-judged or human-reviewed evaluation, and
scheduled benchmark runs (Lab);
e-mail invitations and password reset links (an operator does both with the account CLI),
SSO, multi-factor authentication and API tokens for automation. A script can sign
in as an ordinary account and send the CSRF token, as above; there is no machine
credential for this API yet.
