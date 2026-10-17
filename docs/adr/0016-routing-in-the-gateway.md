# ADR 0016: Routing in the gateway

- Status: Accepted
- Date: 2026-10-12

## Context

Phase 1 resolved `tenax/auto` to one configured deployment. Phase 2 puts the
router there. The integration has to keep the hot path's promises (a governed
request is never served ungoverned, a database problem never becomes a wrong
answer, telemetry never slows a response) and has a few places where SPEC.md
leaves room.

## Decisions

**One snapshot per request, read fresh.** The gateway reads the policy pointers,
the evidence (evaluation sets and quality results for the request's task class)
and the output statistics on one connection per request. The policy *documents*
are immutable and cached by version id, bounded. Pointers and evidence are not
cached: an activation or a rollback takes effect on the next request, and the
reads are small and indexed. A bounded-staleness cache is an optimisation to make
after measuring, and SPEC.md 16.3's routing budget excludes database time.

**Fail closed.** If routing state cannot be read within
`ROUTING_STATE_TIMEOUT_SECONDS`, or a stored policy cannot be read as a policy,
the request is refused (`503`, retryable, or `500`). There is no "route
somewhere" fallback, and no policy in force is `POLICY_NOT_FOUND` rather than the
old default deployment. Readiness also checks the routing tables.

**A named deployment is still governed.** `model: "<alias>"` removes the choice,
not the constraints: the policy's provider, region, cost, deadline and quality
gate checks are applied to that one alias, and a project with no policy in force
is refused. SPEC.md 5.4 says explicit aliases "still enforce
auth/capabilities/budgets" and 7.2 lists the policy among the hard constraints.
Two things stay as they were: a capability the deployment lacks is reported as
`UNSUPPORTED_FEATURE` (the more useful answer, and Phase 1's), and the policy's
`allowed_model_aliases` pool does not restrict explicit aliases, because the
catalog is the project's approved set. (Phase 3 made that literally true: aliases
are per project, [ADR 0019](0019-catalog-in-the-database.md), so the rule stands.)

**`NO_ELIGIBLE_DEPLOYMENT` is `422`**, with the per-candidate reason codes in the
message. SPEC.md 5.8 maps "incompatible capabilities" to 422; a 5xx would be
retried automatically by the SDKs for a result that will not change. The codes
are policy vocabulary and the client's own aliases, never upstream detail.

**The policy caps the call.** `deadline_ms`, `timeout_connect_ms` and
`timeout_first_byte_ms` shorten the selected deployment's own timeouts for this
call (never lengthen them). Without this a policy's deadline would only govern
eligibility, not the request.

**Recording is off the request and bounded.** Decisions, shadow evaluations and
usage observations go through a bounded queue to one worker. A full queue drops
the new item and counts it; a failing database counts a failure and carries on.
A stuck database delays and fails no response (tested).

**Observe mode computes in the worker.** The shadow evaluation runs on the
recorder's worker from the served request's snapshot, and stores would-select,
eligibility and *estimated* cost and latency. It makes no upstream call. A
request that named its deployment has no routing choice, so it has no shadow
decision.

**Learning uses reported usage from completed requests only.** A request that
finished with provider-reported completion tokens updates a per-deployment and a
task-class rolling average (an atomic upsert, windowed so it keeps adapting).
Interrupted streams, estimated usage and responses without usage teach nothing
(SPEC.md 7.4).

**Route headers are opaque by default.** `x-tenax-route-id` and
`x-tenax-policy-version` are always sent; `x-tenax-provider` and `x-tenax-model`
only when `EXPOSE_ROUTE_DETAILS` is on, standing in for the per-project privacy
setting of SPEC.md 5.5.

## Consequences

- A deployment needs a rate card and a latency prior to be chosen. Declared
  numbers are labelled with a source and a verified flag, and the explanation
  carries them, so "estimated" is never presented as "measured".
- Phase 4 slots in beside this: the engine already returns the ranking (the
  eligible backups, in order) and the policy already carries `max_total_attempts`
  and the retry and fallback rules, which are validated and stored but not acted
  on yet.
- The decision tables are written by the gateway directly, so the Compose smoke
  test reads them back through the real PostgreSQL schema to catch drift between
  the two services' table definitions.
