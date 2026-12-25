# Runbooks

What to do when something goes wrong, for the operator of a Tenax pilot (SPEC.md 16.4).
Each runbook says how you notice, what the system already does on its own, and the steps.
Commands assume the Compose stack (`docker compose ...` in the repository root); for the
staging stack add `-f deploy/staging/compose.yml`.

Two tools run inside the control-api image with direct database access, so run them only
from a machine that can already reach the database. Both write audit events under
`--actor`:

```bash
docker compose run --rm --no-deps control-api python -m app.admin_cli --help    # people
docker compose run --rm --no-deps control-api python -m app.policy_cli --help   # policies
```

Every request has a request id (`x-tenax-request-id`, `req_...`). Ask for it first: it
finds the request, its attempts and its decision in **Insights > Requests**, and the
gateway's log line.

| Runbook | |
|---|---|
| [Alerts](#alerts) | What to watch |
| [A provider is down](#a-provider-is-down) | Circuit open, fallbacks, `502`/`503` |
| [Redis is down](#redis-is-down) | Governed traffic refused with `503 INTERNAL_ERROR` |
| [The database is down](#the-database-is-down) | Everything refused with `503` |
| [Budget reconciliation](#budget-reconciliation) | Spend does not add up |
| [A virtual key leaked](#a-virtual-key-leaked) | Someone else is spending a project's quota |
| [A secret leaked](#a-secret-leaked) | Provider key, private key, token, database password |
| [An account is locked, lost or compromised](#an-account-is-locked-lost-or-compromised) | People |
| [Roll back a policy](#roll-back-a-policy) | A policy change made routing worse |
| [A canary was rolled back, or is not served](#a-canary-was-rolled-back-or-is-not-served) | Policy canaries |
| [Stop live shadow calls](#stop-live-shadow-calls) | Extra calls cost too much or went wrong |
| [The recorder queue is backing up](#the-recorder-queue-is-backing-up) | Dropped shadow decisions and observations |
| [A request has no trace](#a-request-has-no-trace) | Tracing gap |
| [An organization asks for its data to be deleted](#an-organization-asks-for-its-data-to-be-deleted) | Retention and deletion |
| [Restore from a backup](#restore-from-a-backup) | Data loss |

## Alerts

Tenax sends nothing by itself. Scrape the gateway's `/metrics` on its internal port
([metric list](../api/gateway.md#metrics)) and watch the services' health endpoints. A
starting set, for a pilot's traffic:

| Alert | Expression (PromQL) or check | Runbook |
|---|---|---|
| Gateway not ready | `GET /health/ready` is not `200` for 1 minute | Redis / database below |
| Control API not ready | `GET /health/ready` on the control API is not `200` for 5 minutes | [The database is down](#the-database-is-down) |
| Errors | `sum(rate(tenax_requests_total{status!="ok"}[5m])) / sum(rate(tenax_requests_total[5m])) > 0.05` (every status but `ok`, client disconnects and budget refusals included) | [A provider is down](#a-provider-is-down) |
| A circuit is open | `max(tenax_provider_circuit_state) == 1` for 5 minutes | [A provider is down](#a-provider-is-down) |
| Overhead above the hypothesis | `histogram_quantile(0.95, sum by (le) (rate(tenax_gateway_overhead_seconds_bucket[10m]))) > 0.075` | Check the database's latency and the gateway's CPU |
| Refusals by Tenax itself | `sum(rate(tenax_requests_total{status="internal_error"}[5m]) or vector(0)) + sum(rate(tenax_requests_refused_total{code="internal_error"}[5m]) or vector(0)) > 0` (outages answer `503 INTERNAL_ERROR`, retryable) | Redis / database below |
| Telemetry dropped | `increase(tenax_telemetry_events_dropped_total[15m]) > 0` | [The recorder queue is backing up](#the-recorder-queue-is-backing-up) |
| Spend uncertain | `rate(tenax_estimated_upstream_cost_total[1h]) > 0` | [Budget reconciliation](#budget-reconciliation) |
| Lab worker | the `lab-worker` container is unhealthy | [Lab](lab.md#the-worker) |
| Backups | the newest file in your backup store is older than 26 hours | [Backups](backups.md) |

Insights also computes alerts from the records when a page is read (`BUDGET_EXHAUSTED`,
`CIRCUIT_OPEN_SKIPS`, `REQUESTS_STUCK`, ...); see [Insights](insights.md#alerts).

## A provider is down

**Notice:** errors rise for one provider; `tenax_provider_circuit_state` is `1` for its
deployments; Insights shows `CIRCUIT_OPEN_SKIPS`; clients get `UPSTREAM_UNAVAILABLE`,
`UPSTREAM_TIMEOUT` or `NO_ELIGIBLE_DEPLOYMENT` if nothing else is eligible.

**Already happening:** requests retry and fall back to the next eligible deployment before
the first byte; the circuit takes the failing deployment out of routing and probes it again
after its cool-down. A stream that has started is never moved to another model.

1. Confirm it is the provider: the provider's status page, and the `error_class` label of
   `tenax_upstream_attempts_total` (`timeout`, `rate_limited`, `server_error`, ...).
2. If no other deployment is eligible, either wait, or publish and activate a policy
   version that allows another provider the organization has configured. Never loosen a
   hard constraint (region, capability, quality gate, budget) to get traffic through.
3. To take a deployment out by hand, **disable** it in the console (from the next
   request). Re-enable it when the provider recovers; the circuit closes after a
   successful probe.

More: [resilience-and-spend.md](resilience-and-spend.md#runbook-a-deployment-keeps-being-skipped-circuit-open).

## Redis is down

**Notice:** the gateway's readiness says `"coordination": "failed"`; governed requests
get `503 INTERNAL_ERROR` ("... temporarily unavailable") with `retryable: true`.

**Already happening:** the gateway refuses rather than serve without rate limits, circuit
breakers and concurrency limits. Spend is in PostgreSQL, so nothing about money is lost.

Bring Redis back (`docker compose up -d redis`); the gateway recovers on the next request.
Counters and circuit states start fresh. Details:
[resilience-and-spend.md](resilience-and-spend.md#runbook-redis-outage).

## The database is down

**Notice:** both services' readiness fail; requests get `503 INTERNAL_ERROR`
(`retryable: true`); the console's service status page says which service is down.

**Already happening:** nothing is served unrecorded: a request whose ledger row and
decision cannot be written is refused before any provider is called (ADR 0034).

1. `docker compose ps postgres` and `docker compose logs --tail 100 postgres`. Disk full
   is the usual cause: check the volume.
2. When PostgreSQL is back, the services reconnect by themselves; check `/health/ready`.
3. Requests that were in progress when it went away may stay `in_progress`
   (Insights: `REQUESTS_STUCK`); their budget holds expire by themselves. If the database
   stalls rather than stops, a request waits out one database timeout (2 s) at most: one
   already served gets its answer and is left `in_progress`, a new one is refused and
   may be left `in_progress` too, without an attempt: no provider was called for it
   (ADR 0044, ADR 0045, [load tests](load-tests.md#results)).
4. If the data is damaged, [restore from a backup](#restore-from-a-backup).

## Budget reconciliation

See [resilience-and-spend.md](resilience-and-spend.md#runbook-budget-reconciliation): how
a period's spend is the sum of its attempts' costs plus expired holds, the SQL to check it,
and what `UNCERTAIN_SPEND` means.

## A virtual key leaked

**Notice:** traffic from a key you do not expect (Insights by key), or someone reports it.

1. In the console (**API keys**) or `POST /api/v1/projects/{id}/keys/{key_id}/rotate`
   with `grace_seconds: 0`: the old key stops at its next request, and the application
   gets the new one, shown once. To stop it with no replacement, revoke it (`DELETE`).
2. Check what it spent: Insights, filtered by that key, since the leak.
3. If the project has no budget, set one now (**Budgets**) so the next leak is bounded.
4. The audit log records the rotation; record the incident with the key's prefix (never
   the key).

## A secret leaked

| What | Do |
|---|---|
| A provider's API key | Disable the provider account in the console (routing stops within 2 s), revoke the key at the provider, **Replace** the credential, **Verify**, enable |
| The gateway's credential private key | Generate a new keypair and roll it in ([credentials](credentials.md#rotating-the-keypair)); every organization replaces its credentials; retire the leaked key. A database dump plus this key opens every credential |
| The Lab worker's private key | The same procedure with `LAB_DATA_*` keys; evaluation sets must be uploaded again |
| `INTERNAL_API_TOKEN` | Generate a new one, put it in the gateway's, the control API's and the lab-worker's secret, restart all three together (verification and Lab fail for the seconds between) |
| The database password (`tenax`) | `ALTER ROLE tenax PASSWORD '...'` in psql, update the secret, restart the control API, the jobs and the lab-worker |
| The gateway's database password | Change the `gateway_database_password` secret and the gateway's `database_url`, run the migrate job (it applies the new password), restart the gateway |
| The Redis password | Change it in Redis's secret and in every `redis_url`; restart Redis and the gateway |
| A session cookie | `admin_cli revoke-sessions EMAIL` ends that person's sessions |

With the staging layout (ADR 0035) each secret is one file in `deploy/staging/secrets/`:
replace the file and restart the services that read it. Rotation of a file never needs an
image rebuild.

## An account is locked, lost or compromised

Tenax sends no e-mail (ADR 0036), so an operator does these after confirming who is asking
by some other channel (a call, the organization's owner):

| Situation | Command |
|---|---|
| Locked after failed sign-ins | `admin_cli unlock EMAIL` (or wait `LOGIN_LOCK_SECONDS`) |
| Forgotten password | `admin_cli reset-password EMAIL --password-stdin` with a temporary password given privately; ends all sessions. The person changes it on **Your account** at once |
| Compromised | `admin_cli disable EMAIL` (ends every session and refuses sign-in), then review the audit log of each organization for their actions; `enable` after a reset |
| Signed in on a lost laptop | `admin_cli revoke-sessions EMAIL` |
| A whole address is being refused (`429` at sign-in) | Many failures from one address or /64. Wait for the window (`LOGIN_IP_WINDOW_SECONDS`), or find the cause in the control API's log; the address is stored only as a hash |
| A new person | `admin_cli create-user EMAIL --password-stdin`, then `add-member EMAIL --org ORG_ID --role ROLE` (or an owner adds them in the console once they exist) |

Every command is audited (`auth.*` and `user.*` events) in each organization the person
belongs to.

## Roll back a policy

**Notice:** after a policy version was activated, cost, latency or errors got worse
(Insights, by policy version).

1. Console: **Policies**, the policy, **Roll back**, or activate any earlier version.
   Terminal: `policy_cli rollback POLICY --actor you`. API:
   `POST /api/v1/projects/{id}/policies/{name}/rollback`.
2. It applies from the next request; requests in progress keep the version they started
   with. Nothing is restarted and no version is edited (versions are immutable).
3. The audit log has a `policy.activated` event with the version.

## A canary was rolled back, or is not served

**Rolled back:** the audit log has `canary.rolled_back` by `system:canary-watch`, with the
guardrail in its reason. All requests use the active version again; nothing needs undoing.

1. Open the canary on the policy's page. The comparison is kept as of its end.
2. In the Decision Explorer, filter by the policy and *failed*, and open requests that the
   candidate decided.
3. Fix the policy, publish a new version, and compare it in [Lab](lab.md#is-it-better) before
   the next canary. If the comparison looks like chance (few requests, an interval close to
   zero), start it again with a higher `min_samples` or a larger share.

**Running but not served** (`candidate_served: false`): nobody checked its guardrails in the
last two minutes, so the gateway serves the active version. Check the `lab-worker` container
and its log, and its connection to PostgreSQL. It resumes by itself after the next check. A new
canary is in this state until its first check, normally for under 10 seconds.

## Stop live shadow calls

1. **For one project:** **Insights → Observe mode → End live shadow**, or `DELETE
   /projects/{id}/live-shadow`. No new sample is taken from the next request; calls already
   queued may still finish (at most 32 per gateway).
2. **Everywhere:** set `LIVE_SHADOW_ALLOWED_HOSTS` to empty on the gateway and restart it.
3. What they cost is in **Usage and cost**, and each call is in the Decision Explorer, made by
   *Live shadow*.

## The recorder queue is backing up

**Notice:** `tenax_telemetry_events_dropped_total` grows; the gateway logs that it dropped
a record.

**What is lost:** only off-path records: shadow decisions (observe mode), output-token
observations (the estimator's input) and key last-used times. Requests, attempts, spend
and served decisions are written on the request path and are never dropped (ADR 0034).

1. The database is slow or the gateway is overloaded: check PostgreSQL's latency and the
   gateway's CPU.
2. `DECISION_QUEUE_SIZE` (default 1000) can be raised; it costs memory, not latency.
3. Run more gateway instances behind the proxy if the load is real.

## A request has no trace

**Notice:** a client quotes a request id that Insights cannot find.

1. Was it refused before routing (`401`, `400`, an unknown alias, a key's rate limit)?
   Those are not governed and have no ledger row by design; the gateway's log has a line
   with the request id and code, and `tenax_requests_refused_total` counts it.
2. Was it older than the retention window (`RETENTION_TRACE_DAYS`, default 90)? Then it
   was deleted.
3. Was it one of Lab's own calls (`origin = lab` in Insights)? Its decision is in the Lab
   run that made it, not in the request's trace (ADR 0030). A live shadow call
   (`origin = shadow`) has none either: its trace says which policy chose it.
4. Otherwise it should exist: every application request that passed authentication and
   routing has a ledger row and its decision, written before any provider was called. The smoke test
   checks this (`every routed request has its decision`). If one is missing, it is a bug:
   keep the gateway's log lines for that request id and report it.

## An organization asks for its data to be deleted

Tenax stores no prompts or responses. What it holds for an organization: its members'
accounts, projects, provider accounts (credentials sealed), deployments, policies, keys
(hashes), budgets, request metadata, Lab runs and evaluation sets (sealed), and audit
events.

- **Old request metadata**: the retention job removes it on a schedule
  ([retention](retention.md)); to remove it sooner for everyone, lower
  `RETENTION_TRACE_DAYS` (at least 35) and run `python -m app.retention --apply`.
- **One organization, everything**: there is no endpoint that deletes an organization in
  the pilot. An operator does it in SQL, children first, in one transaction, after taking a
  backup; the order is the reverse of the foreign keys (the smoke test's clean-up shows
  it). Keep the organization's audit events unless the request includes them and your own
  obligations allow it. Record the request, who confirmed it and when it was done.
- **One person**: an owner removes them from the organization in the console; an operator
  can `disable` the account. Their e-mail stays in audit events as the actor of past
  changes.

Backups keep deleted data until they expire (14 days in the suggested schedule); say so
when you confirm the deletion.

## Restore from a backup

See [backups](backups.md#restoring-for-real). Prove a backup restores before you need it:
`uv run scripts/tasks.py restore-drill`.
