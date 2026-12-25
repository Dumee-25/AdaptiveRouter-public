# Changelog

What changed for applications calling the gateway (`/v1`), for people using the console
and control API (`/api/v1`), and for operators. The API versioning rule is in
[the gateway API](docs/api/gateway.md#versioning): within `v1`, changes are additive.
Nothing is released or tagged yet; entries are by phase.

## After Phase 8

### Applications (`/v1`)

- `max_tokens` is sent to OpenAI's own API (`api.openai.com` and its regional hosts) as
  `max_completion_tokens`. OpenAI deprecated the old name and its reasoning models refuse
  it. Nothing changes for callers, or for any other server.
- **A request without `max_tokens` now has an output limit on every provider**: the policy's
  `max_output_tokens_bound`, or the deployment's own limit if lower. A longer answer ends
  there with `finish_reason: "length"`. Only the Anthropic adapter did this before; on
  others an answer could cost more than the budget held for it (ADR 0051).

### Operators must

- Check each policy's `max_output_tokens_bound` is long enough for clients that send no
  `max_tokens` (the templates use 1024), and higher for reasoning models.

## Phase 8: adaptive quality optimisation

### Applications (`/v1`)

- No change to the request or response contract.
- A share of a policy's requests may be decided under a canary's candidate version, which
  can loosen none of the active version's hard constraints (ADR 0047).
- Where an administrator approves it, a copy of a sampled request is sent to a second model
  after the response is finished (ADR 0048). The response and its latency are unchanged.

### Console and control API (`/api/v1`)

- Quality evidence shows its sample size and 95% interval in explanations (schema version 4)
  and on the trace page. Policies accept `quality_basis: "lower_bound"` on a gate and on
  `weighted` routing (ADR 0046). The default is unchanged.
- **Canaries** on a policy's page: a share of requests on another published version, with
  guardrails that roll it back, promote and stop.
- **Live shadow** on the Observe mode page: approve, watch and end. New permission
  `shadow.run_live` (owner, admin).
- A live benchmark's report says whether a policy is better than the first one, with an
  interval, a failure analysis and a check that the cases were held out; and whether the
  quality evidence behind gates holds on those cases (ADR 0049). New workload
  `intent-held-out`.
- **Insights → Calibration**: the router's predictions beside what happened.
- Request lists and usage include calls with `origin: "shadow"`.

### Operators must

- Run the migrate job: revisions `0011` (canaries) and `0012` (live shadow) add tables,
  two nullable columns on `inference_requests`, and grants for `tenax_gateway`.
- Keep the `lab-worker` running if canaries are used. Without it no candidate is served.
- Decide on `LIVE_SHADOW_ALLOWED_HOSTS` (gateway). It is empty by default, which turns live
  shadow off whatever a project approves.

### Added for operators

- Settings `LIVE_SHADOW_ALLOWED_HOSTS` (gateway) and `CANARY_CHECK_SECONDS` (`lab-worker`, 10).
- The metric `tenax_live_shadow_samples_total`.
- Runbooks for a canary that was rolled back or is not served, and for stopping live shadow.

### Known limits

- Improvement has been demonstrated only on the mock's synthetic labelers.
- Live requests have no known answer, so canaries and live shadow measure failures, latency
  and cost, not answer quality.
- No learned selection (ADR 0050).

## After Phase 7

### Performance

- One gateway process serves about 120 requests a second at saturation, up from about 67 on
  the same machine and day, and 106 with a hard budget, up from 46. The overhead hypothesis
  (p95 <= 75 ms) held at every rate tried, up to 40 a second, and the pilot is supported up
  to 20 per process (it was 12). A request makes about 8 round trips to PostgreSQL and Redis
  instead of about 24 (ADR 0045, [load tests](docs/operations/load-tests.md#results)).
- With a hard budget, a reservation no longer sums the project's costs of the period, which
  made every request slower as the period went on. The old code did not meet the overhead
  hypothesis with a hard budget even at 12 requests a second.

### Resilience

- If PostgreSQL stalls while a request is being recorded or its budget held, the request is
  refused as before, but what it wrote may still be stored once the database answers: an
  `in_progress` request without an attempt, or a hold that expires and is charged at its
  upper bound (ADR 0045).

### Operators

- `tasks.py load` runs its paced phase for at least 60 s after a 10 s rest, at 20 requests a
  second by default, and reports the share of requests within 75 ms.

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
- Insights counts only application requests in its decision coverage. Tenax Lab's calls
  no longer raise `DECISIONS_NOT_RECORDED` (a Lab run keeps its decisions with the run, and
  a playground call has none), and a Lab call's trace says so. The alert and the trace describe
  decisions as written with their request (ADR 0034).
- A change to a provider account, deployment, alias, credential or rate card reaches the
  gateway within 2 seconds, not on the very next request: each gateway process keeps a
  project's catalog that long (ADR 0043). Keys, policies and budgets still apply on the
  next request.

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
- `tasks.py backup`, `restore-drill`, `load` (paced and saturating phases, `--rate`),
  `scan`.
- Runbooks, threat model, onboarding guide, release checklist, pilot operating envelope.
- Gateway settings `DATABASE_POOL_SIZE` (20), `DATABASE_MAX_OVERFLOW` (10),
  `DATABASE_PRE_PING` (off) and `DATABASE_POOL_RECYCLE_SECONDS` (1800). One process now
  holds up to 30 database connections; keep the total under PostgreSQL's
  `max_connections`.
- Gateway setting `CATALOG_CACHE_SECONDS` (2; 0 to 10, 0 turns the cache off).

### Resilience

- When PostgreSQL stops answering, a request waits out one database timeout (2 s) at
  most, served or refused (ADR 0044). Before, a request already in flight could be held
  about 7 s, and up to about 20 s when psycopg's cancellation of a timed-out query also
  had to time out. Readiness answers within its probes' timeouts too.

### Performance

- One gateway process serves 58 to 64 requests a second, up from about 34: a pool sized to
  the process, reads without a transaction, the catalog statement built once, no
  connection test on every checkout (ADR 0042), and each project's catalog kept for 2 s
  (ADR 0043).

### Known limits

- The overhead hypothesis (p95 <= 75 ms) holds up to about 15 requests a second per
  gateway process, not at 20; the pilot is supported up to 12 (raised since, see above)
  ([load tests](docs/operations/load-tests.md#results)).

### Security

- `cryptography` 47 → 50 and `opentelemetry-api` 1.45 → 1.46 for published advisories.
- The egress check refuses numeric and IPv4-mapped spellings of blocked addresses and
  non-ASCII host names.

## Phases 0 to 6

The gateway, AdaptiveRouter, Connect and multitenancy, resilience and governed spend,
Insights and Lab; see the README and ADRs 0001 to 0031.
