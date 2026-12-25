# Pilot operating envelope

What a Tenax pilot is: the limits within which it is supported, and what it is not.
SPEC.md 19, Phase 7: "a pilot has an explicitly limited, supportable operating envelope,
written down". Anything outside this page is not supported until the owner says so.

## Who

- **A small number of known organizations**, each invited by the operator, each with a
  named contact the operator can reach outside Tenax (for account recovery, ADR 0036).
- Sign-up is off. The operator creates people's accounts (`admin_cli`); an organization's
  owner then adds them to the organization.
- Each organization brings its own provider accounts (BYOK). Tenax resells nothing and
  processes no payments.

## What traffic

| Supported | Not supported |
|---|---|
| `POST /v1/chat/completions`, the documented subset ([gateway API](../api/gateway.md)), streaming and not | Tools and function calling, `response_format`, `n > 1`, images, audio, embeddings, the Responses API: rejected with `UNSUPPORTED_FEATURE` |
| `GET /v1/models` | |
| OpenAI-compatible upstreams and Anthropic's Messages API, on hosts the operator allows | Arbitrary URLs; providers that need request signing (AWS Bedrock, Vertex AI) |
| Text the organization may send to its chosen providers | Data that needs a contractual or regulatory regime Tenax has not been assessed for (health records, payment card data, government classified data). Tenax claims no SOC 2, ISO 27001, HIPAA or GDPR certification |

## How much

Measured after Phase 7 ([load tests](load-tests.md#results)), on projects without a budget
and with a hard one: one gateway process serves 105 to 127 requests a second on the
development machine before it saturates a CPU, and keeps its overhead within SPEC.md 16.3's
hypothesis (p95 <= 75 ms) at every rate tried, up to 40 requests a second of independent
traffic. The pilot is supported up to **20 requests a second per gateway process** on
comparable hardware; the rest is margin for hosts, networks and traffic that differ from the
test's. Above that, run more gateway processes behind
the proxy (they are stateless and share PostgreSQL and Redis; each holds up to 30
database connections by default) and measure again with `tasks.py load --rate`.

Per-key and per-deployment limits, and project hard budgets, are expected on every
production key; the defaults are unlimited.

## How available

- **No SLA.** SPEC.md 16.3's figures are engineering hypotheses. Support is best effort,
  in the operator's working hours.
- **One host.** The staging layout (one machine, Compose) is the supported shape. There is
  no high availability: a host failure is an outage until the host or a restore is back.
- **Planned downtime**: upgrades stop the stack for the migration (usually seconds); the
  operator announces them.
- **Data loss on restore**: up to the last daily backup (24 hours), restored in the time
  the drill measures plus the operator's response time. Budgets may under-count until
  their period rolls over after a restore.
- Without Redis or PostgreSQL the gateway refuses requests (retryable `503`) rather than
  serve them unlimited or unrecorded. Applications must retry with backoff.
- If PostgreSQL stalls rather than stops, a request waits out one database timeout
  (2 s) at most before it is answered or refused (ADR 0044). A request caught that way
  can be left `in_progress` without its attempt records, even if it was refused; its
  budget hold is charged at its upper bound when it expires.

## What is kept

- **No prompts or responses**, ever, in the database or logs.
- Request metadata (who, which model, policy, status, timing, tokens, cost, the routing
  explanation): 90 days by default, deleted by the retention job ([retention](retention.md)).
- Audit events: kept for the pilot's duration.
- Backups: 14 days, encrypted, off the host.
- Providers keep what they are sent under their own terms; Tenax cannot change that.

## Security posture

| In place | Not in the pilot |
|---|---|
| TLS at the proxy, HSTS, a Content-Security-Policy | Nonce-based script CSP (ADR 0037) |
| Provider credentials sealed; only the gateway opens them | A KMS or HSM holding the private key (ADR 0038): it is a file on the gateway's host |
| A revoked key or a policy rollback applies on the next request; disabling a provider account or replacing its credential within 2 s (ADR 0043) | Pushing catalog changes to the gateways at once |
| Gateway on its own least-privilege database role (ADR 0032) | Separate schema-owner and runtime roles for the control API |
| Internal routes and metrics on an unpublished port (ADR 0033) | Authentication on `/metrics` beyond network reachability |
| Passwords hashed, lockout, per-address limits, idle sessions, password change | MFA, SSO, e-mail invitations, self-service password reset (ADR 0036) |
| Secrets as files, never in the environment (ADR 0035) | Automatic secret rotation |
| Dependency and secret scanning in CI | A third-party penetration test |
| Tenant isolation tested on every API | PostgreSQL row-level security |

## What the operator must do

- Run the [onboarding](onboarding.md) steps and keep the staging layout's shape.
- Back up daily, run the restore drill monthly, run retention daily.
- Watch the [alerts](runbooks.md#alerts) and follow the [runbooks](runbooks.md).
- Keep `UPSTREAM_ALLOWED_HOSTS` to the providers the organizations use, and
  `LAB_LIVE_ALLOWED_HOSTS` to what Lab may spend on. Leave `LIVE_SHADOW_ALLOWED_HOSTS` empty
  unless the pilot has agreed that copies of its requests may go to another model.
- Keep the `lab-worker` running: without it no policy canary is served.
- Apply dependency updates when `tasks.py scan` reports an advisory.
- Run the [release checklist](release-checklist.md) before every upgrade.

## When to revisit

Before any of these: more organizations than the operator can know by name, public
sign-up, a second host or region, regulated data, an SLA, or a customer asking for a
certification. Each needs the "not in the pilot" items above that it touches.
