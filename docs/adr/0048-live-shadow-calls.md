# ADR 0048: Live shadow calls are approved, sampled, limited and off the request path

- Status: Accepted
- Date: 2026-12-22

## Context

Observe mode (ADR 0016) records what a shadow policy would have chosen and calls nothing, so
its cost and latency differences are estimates. SPEC.md 7.10 allows a live shadow mode that
makes extra upstream calls. Such a call costs money and sends an application's request to a
model its policy did not choose, so it cannot be a side effect of observe mode.

## Decision

1. **It needs its own approval**, by a role with `shadow.run_live` (owner, admin), with two
   explicit confirmations (`confirm_billable`, `confirm_content_sharing`), a share of
   requests (1 to 50%), a daily spending limit and an end date (at most 30 days). The
   approval is for one shadow version: choosing another ends it. Approving and ending are
   audited.
2. **The operator decides which hosts may be called**: `LIVE_SHADOW_ALLOWED_HOSTS`,
   intersected with `UPSTREAM_ALLOWED_HOSTS`. Empty, the default, permits none; Compose sets
   the mock.
3. **The policy in force must accept the deployment too**, for this request, as if it had
   been named: region, provider, capability, price, budget, circuit and quality gate. A
   shadow policy cannot send content where the served policy would not.
4. **Off the request path.** The served answer is finished first. The item waits in a small
   in-memory queue (32, for at most 30 seconds) and a full queue drops it. The caller never
   waits, never sees the second answer, and never pays latency for it.
5. **Each call is an ordinary attempt**: admission, budget reservation, metering, and a ledger
   row with `origin = 'shadow'`. It is tried once, because a retry would hide the failure it
   is there to count. The daily limit is charged with the call's upper bound in one
   conditional statement before the call and corrected afterwards.
6. **Only outcomes are stored** (`live_shadow_results`): success, latency, cost, and whether
   the two answers were the same text. Not the request, nor either answer.
7. **The report is paired**: the same requests on both routes, with intervals (ADR 0046), the
   routes compared, and what was skipped and why.

## Consequences

- Shadow calls count against the project's budgets, a deployment's concurrency and rate caps,
  and its circuit breaker. A shadow of a struggling deployment can open its circuit, which
  then also protects served traffic. A project with a hard budget should leave room for the
  daily limit.
- Insights' traffic, usage and latency views include these calls, as they include Lab's, and
  the request list can filter them by origin. Decision coverage counts applications' requests.
- **Agreement is not quality.** Two equal answers can both be wrong, and two different ones
  both right. The report and the console say so.
- Streams are compared by time to first chunk. Their answers are not compared.
- A restart loses the queued items. A crash during a call leaves its upper bound charged.
