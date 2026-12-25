# Insights: reading what the gateway did

Insights shows what the gateway recorded about each governed request: where it was routed
and why, every attempt, what it cost and how long it took. Every number comes from the
gateway's own rows in PostgreSQL, computed when the page is read. Nothing is sampled,
cached or invented. The design is in
[ADR 0028](../adr/0028-insights-read-model.md), and the API in
[control-api.md](../api/control-api.md#endpoints).

## Where to look

| Question | Console | Needs |
|---|---|---|
| How much traffic, how fast, what is failing? | **Insights → Traffic and latency** | `insights.read` (every role) |
| What did it cost, by project, deployment, provider, task class, key or day? | **Spend → Usage and cost** | `spend.read` (owner, admin, engineer, analyst) |
| What happened to one request? | **Insights → Decision Explorer**, then a request | `traces.read` (owner, admin, engineer, analyst) |
| Would the shadow policy route differently? | **Insights → Observe mode** (the selected project) | `insights.read`; cost estimates need `spend.read` |
| What did the shadow policy's choices really do? | The same page, once live shadow is approved | `insights.read`; cost needs `spend.read` |
| Are the router's numbers right? | **Insights → Calibration** (the selected project) | `insights.read`; cost needs `spend.read` |
| Is the canary safe? | The policy's page, *Canary* | `policies.read`; cost needs `spend.read` |
| Anything I should know right now? | **Overview**: the last 24 hours and alerts | `insights.read` |

Each page has a window (last hour, 24 hours, 7 days, 30 days) and a project filter. Pages
read themselves again every 15 or 30 seconds; **Pause** stops that, for reading a table
that would otherwise move. Every chart has its numbers as a table under **Show as a
table**, and states are given as words and symbols as well as colour.

## Reading the numbers

**Which requests are counted.** Governed requests: those that got as far as a routing
decision. A request refused before routing (an invalid or revoked key, a malformed body, a
key's own rate or concurrency limit) has no record and is not here; the gateway's access
log has it. Requests are placed in a window by when they started, and everything about a
request (attempts, usage, cost) counts with it.

**Requests and calls.** A request may make several upstream calls: a retry (the same
deployment again), a fallback (the next deployment), and targets skipped without a call
(a circuit open, a deployment at capacity, a budget that could not cover it). "Calls"
count only calls actually sent. Usage by deployment counts a request that fell back under
every deployment it called.

**Spend: calculated and upper bound.**

| Shown as | Means |
|---|---|
| `$0.00012` | Calculated: the provider reported usage, priced with the deployment's rate card (the trace names the rate card) |
| `≤ $0.0004`, "uncertain" | Upper bound: the provider reported no usage (a stream cut short, a provider that does not report), so the attempt was charged the most it could have cost. The true cost is at most this |
| "without a price" | Usage was reported but the deployment had no rate card, so no cost was calculated. Add a price to the deployment |

A total that includes any upper bound is shown with `≤`. The `UNCERTAIN_SPEND` alert says
how many calls in the window were charged that way.

**Latency.** Measured by the gateway. Request duration is over requests that succeeded;
first byte is over calls sent. p50 and p95 are exact (nearest rank over every request in
the window or bucket, with the count shown). A bucket with no requests shows no
percentile, not zero.

**Decisions.** An application request's routing decision is written with its record, in
the same transaction (ADR 0034); a shadow decision is recorded off the response path and
dropped when the recorder is busy (never the request). Before ADR 0034 served decisions
could be dropped too, so older requests may have none: a trace says so, and the overview
counts how many application requests older than a minute have none
(`DECISIONS_NOT_RECORDED`). Tenax Lab's calls are not counted, and their trace says why: a
benchmark or evaluation run keeps its decisions with the run, and a playground call names
its deployment, so it has none.

**The decision margin** is the gap between the selected deployment's score and the
runner-up's, with what the runner-up would need, on each objective alone, to tie. It is
not a confidence or a probability.

**Observe mode** compares what the serving policy chose (the project's default, or the
policy a request named) with what the shadow policy would have chosen, for the same
requests, from the same snapshot. The shadow route is never
called. "Same choice" is measured (both choices were recorded). The cost and latency
difference is **estimated**: the router's own predictions for each route at decision time,
over the newest 1,000 requests with an estimate on both sides. It is not measured savings,
and the page says so.

**Live shadow** is the measured counterpart, for a sample, where an administrator approved it
([routing policies](routing-policies.md#live-shadow)). Both routes were called for the same
requests, so failures, latency and cost are compared pair by pair, with 95% intervals. Only
requests whose routes differed are in it, so its differences are not differences over all
traffic. "Same answer" is agreement, not quality.

**Calibration** sets what the router predicted for the deployment it chose (reliability,
latency, cost) beside what that deployment's first call did
([ADR 0049](../adr/0049-showing-that-a-policy-is-better.md)). **≠ Off** means the prediction
does not fit the 95% interval of the measurement: correct the deployment's declared value, since
every policy that weighs it is using a wrong number. A deployment that is never chosen is never
checked. At most the newest 2,000 requests of the window are used, and the page says so.

**Who made a request.** Applications (`api`), Tenax Lab (`lab`) and live shadow (`shadow`) are
all calls the project pays for, so all three are in the traffic, usage and latency views; the
Decision Explorer filters by *Made by*. A request in a canary says which version decided it.

## Alerts

Alerts are computed from the records when a page is read; nothing is stored or sent.

| Code | Means | What to do |
|---|---|---|
| `BUDGET_EXHAUSTED` | A project's hard budget has no room for this period: requests to it are refused with `BUDGET_EXCEEDED` | Raise the limit on **Budgets**, or wait for 00:00 UTC |
| `BUDGET_ALERT` | Spend has passed a budget's alert threshold | Check **Usage and cost** for what is spending |
| `UNCERTAIN_SPEND` | Some calls in the window were charged an upper bound | Usually streams the client closed early. If one deployment accounts for most of it (**Usage and cost** by deployment), its provider is not reporting usage |
| `RESERVATIONS_EXPIRED` | A budget hold expired before its attempt settled (a gateway stopped mid-request). Its upper bound was charged to the budget but is not in any attempt's cost | Check the gateway's logs around that time |
| `CIRCUIT_OPEN_SKIPS` | Targets were skipped because their circuit was open | See the runbook in [resilience-and-spend.md](resilience-and-spend.md#runbook-a-deployment-keeps-being-skipped-circuit-open) |
| `DECISIONS_NOT_RECORDED` | Some application requests have no recorded decision | Since Phase 7 a served decision is written with the request's ledger row (ADR 0034), so this should not appear for new traffic; for older rows it meant the recorder queue was full. Lab calls are not counted (a Lab run keeps its decisions; a playground call has none). See the [runbook](runbooks.md#a-request-has-no-trace) |
| `REQUESTS_STUCK` | Requests started over an hour ago are still recorded as in progress | A gateway probably stopped before finishing their record; check its logs. Their budget holds expire on their own |

## Checking a number by hand

Every view can be reproduced in SQL (`docker compose exec postgres psql -U tenax tenax`,
or the user in `.env`). For example, a project's spend in a window, split as the console
splits it:

```sql
SELECT coalesce(sum(c.amount_usd) FILTER (WHERE NOT c.uncertain), 0) AS calculated_usd,
       coalesce(sum(c.amount_usd) FILTER (WHERE c.uncertain), 0)     AS upper_bound_usd
FROM upstream_attempts a
JOIN inference_requests r ON r.id = a.request_id
JOIN cost_observations c ON c.attempt_id = a.id
WHERE r.project_id = '<project id>'
  AND r.started_at >= now() - interval '24 hours'
  AND a.outcome <> 'skipped';
```

and the p95 request duration the console shows:

```sql
SELECT count(*), percentile_disc(0.95) WITHIN GROUP (ORDER BY duration_ms)
FROM inference_requests
WHERE project_id = '<project id>' AND status = 'succeeded'
  AND started_at >= now() - interval '24 hours';
```

The smoke test (`uv run scripts/tasks.py smoke`) does exactly this for the development
stack's traffic: it reads each view and compares it with the same query in PostgreSQL.

## Performance

Views read the rows of their window, using an index on
`inference_requests (org_id, started_at)`. A 24-hour window of pilot traffic is quick; a
31-day window of a busy organization reads every request in it. If that becomes slow,
the remedy is rollups derived from these rows (ADR 0029), not caching in the console.
