# ADR 0047: A policy canary compares two published versions, and rolls itself back

- Status: Accepted
- Date: 2026-12-22

## Context

Activating a policy version changes every request at once, and going back needs a person to
notice. Phase 8 asks for "controlled canary policies and rollback", with "no degradation of
fixed compliance constraints".

## Decision

1. **A canary is a second published version of the same policy** on 1 to 50 percent of the
   requests that policy governs. At most one runs per policy. Versions stay immutable; a
   canary is a row (`policy_canaries`), and promoting it moves the active pointer as
   activation does.
2. **The candidate may not loosen a hard constraint** (`loosened_constraints`): cost cap,
   deadline, provider and region allowlists, streaming requirement and quality gates must
   each be at least as strict. Otherwise the start is refused. A looser version can still be
   activated outright: that is a decision about the constraint, made for all traffic.
3. **Assignment is a hash** of the canary's id and the request's id, so it can be recomputed,
   and raising the share only adds requests. The arm is written in the request's ledger row
   (`canary_id`, `canary_arm`). A request that names a model alias is in neither arm, because
   no policy chose for it.
4. **The gateway reads the canary with the policy pointer**, in the same statement: no extra
   round trip, and a canary whose baseline is no longer active is not served.
5. **The Lab worker checks the guardrails** every `CANARY_CHECK_SECONDS` (10), from the same
   query a person sees. A breach ends the canary (`rolled_back`) with an audit event by
   `system:canary-watch`, and the gateway's next request uses the baseline.
   - Failure rate: the difference is above the allowed increase *and* its interval is above
     zero, from 10 finished requests per arm. A refusal counts as a failure.
   - Latency: clearly more than 5% of the candidate's successful requests take longer than
     the allowed multiple of the baseline's p95.
   - Mean cost: above the allowed multiple. Latency and cost are judged only from
     `min_samples` per arm.
6. **Nobody watching means nobody is served the candidate.** The gateway serves it only while
   the last check is less than 120 seconds old, and not before the first check.
7. **Promotion needs evidence.** It is refused (409) on a breach, and with fewer than
   `min_samples` in an arm unless the person accepts that explicitly.
8. **A change of share starts a new stage**, compared from then on: the traffic before and
   after may differ.

## Consequences

- A canary measures failures, latency and cost. Live requests carry no right answer, so it
  says nothing about answer quality, and the console says so.
- The guardrails look at the data many times, so a false rollback is likelier than 5% over a
  long canary. That is the safe direction. For the same reason a canary "within guardrails"
  is not proof that the candidate is as good.
- A breach is noticed within a check interval, not at the failing request, and the candidate
  keeps its share until then.
- Without a running worker no canary is served. That is on purpose, and is a runbook entry.
- Attribution rests on the ledger: when retention deletes requests, the comparison stored
  when the canary ended remains.
