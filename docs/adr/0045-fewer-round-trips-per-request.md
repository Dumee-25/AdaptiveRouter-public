# ADR 0045: Fewer round trips per request, and one statement per write

- Status: Accepted
- Date: 2026-12-22

## Context

ADR 0042 found what limits the gateway's overhead: a request makes about 25 round trips to
PostgreSQL and Redis, and when requests overlap, each trip waits behind the other requests'
work on the one event loop. The catalog cache (ADR 0043) removed the largest read and left
the rest for later.

Logging every statement of one request to the seeded project (an observe-mode policy, no
budget) showed where the PostgreSQL trips went:

| | Trips | Transactions |
|---|---|---|
| Key lookup | 1 | |
| Routing snapshot: pointers, evidence, output statistics, budgets | 5 | |
| Request and decision | 4 | 1 |
| Reservation, to find that there is no budget | 3 | 1 |
| Attempt, usage, cost | 5 | 1 |
| Closing the request | 3 | 1 |
| Off the response path: shadow decision, output statistics | 7 | 2 |

Two more things turned up on the way:

- **A hard budget made it much worse.** Every request of a project changes the same
  `budget_periods` row. A reservation kept that row locked for three trips and a settlement
  for two, and every other request of the project waited meanwhile. Each reservation also
  summed all of the period's costs, in case it was the first of its period. The load test's
  project has no budget, so the documented 12 to 15 requests a second never included this,
  although the pilot envelope expects a hard budget on every production key.
- **Prepared statements were being thrown away.** psycopg prepares a statement on its
  sixth run on a connection, and drops everything the connection has prepared on every
  `ROLLBACK`. The readiness probe read 14 tables in transactions every 5 seconds and
  rolled them back, on whichever connections the pool handed it.

## Decision

1. **The routing state is one statement.** Policy pointers, evidence, output statistics and
   budgets are the parts of one `UNION ALL`, each scoped by the project
   (`app/routing/store.py`). A request now also sees them as of one moment. The catalog
   keeps its own read and its cache, unchanged.
2. **Rows written together are one statement** (`app/writes.py`). On PostgreSQL all but the
   last become data-modifying `WITH` queries of the last. Run outside a transaction, a
   statement is a transaction of its own, so the rows are stored together or not at all:
   the decision still goes with its request (ADR 0034).
3. **The attempt that ends a request is written with the request's outcome.** Earlier
   attempts, the failed and skipped ones, are written as they end, as before. If the
   combined write fails, the request is closed without that attempt, inside the same
   timeout.
4. **A budget is held in one statement and settled in the write that records the attempt**
   (`app/metering/budgets.py`). The hold locks the project's counters in the order of their
   budgets' ids, compares the locked values with the limits, and adds to all of them or to
   none. What it cannot do (open a period's first counter, tell a refusal from a missing
   budget) runs in a transaction, as all of it did before. The period's past costs are
   summed when its counter is opened, not on every reservation.
5. **The first attempt skips the reservation when the project has no budget**, which the
   snapshot read a few milliseconds earlier says. Every later attempt looks again.
6. **Statements are built once and stay prepared.** The probes read without a transaction,
   a statement is prepared on its second run, and the pool lends the connection it got back
   last, so a few connections do most of the work.
7. **Off-path telemetry is one statement per record** too, since it shares the event loop.

A served request now makes 4 round trips to PostgreSQL (key, routing state, request with
decision, outcome with attempt) and 3 to Redis, where it made 21 and 3. With one hard budget
it makes 5 and 3, where it made 27 and 3. Off the response path 7 became 2. The catalog is
one more trip every 2 seconds, and a key with limits one more to Redis, as before.

## Consequences

- **The hypothesis holds at every rate measured, up to 40 requests a second per process**,
  with and without a hard budget: 99.2% to 100% of requests were within 75 ms at 20 a second
  and above. On the same stack the old code was below 95% in two of three runs at 25 a second
  without a budget, and in every run with one, from 12 a second up. The mean overhead at 20 a
  second went from 36 to 15 ms without a budget, and from about 69 to 20 ms with one
  ([load tests](../operations/load-tests.md#results)).
- One process serves 118 to 127 requests a second at saturation, up from 66 to 68, and 105 to
  107 with a hard budget, up from 45 to 46.
- The pilot envelope supports 20 requests a second per process (it was 12), and the load
  test checks that rate by default. The measured limit is higher, but only this one machine
  and the mock model stand behind it.
- At saturation the queue for off-path telemetry drops more records than before, because one
  worker now has to keep up with twice the requests. It dropped none in any paced run.
- **A refused request can leave a trace.** With `BEGIN` and `COMMIT` around it, a write that
  timed out was rolled back unless only the `COMMIT`'s answer was lost. A single statement
  that reached the server may be committed once the server answers again. So a request
  refused because PostgreSQL stalled can appear later as `in_progress` with its decision
  and no attempt (nothing was sent upstream), and a hold can appear that nobody settles;
  that one expires and is charged at its upper bound, as any lost hold (ADR 0025). Spend is
  over-counted, never under-counted. This replaces "nothing it did is committed" in ADR
  0044; its bound of one database timeout per request is unchanged, and tested.
- **A budget created between a request's snapshot and its first attempt** counts from the
  project's next request. Before, the reservation would have seen it.
- **The unit tests cannot run these statements.** SQLite has no data-modifying `WITH`, so
  there the same writes run in a transaction, one after another. The smoke test runs the
  real ones, now with a hard and a soft budget charged together under concurrent requests.
  A change to `app/writes.py` or `app/metering/budgets.py` is not tested until `smoke` has
  run. Two mistakes that only PostgreSQL showed: a parameter with the name of an inserted
  column (SQLAlchemy takes it for that column's value), and a parameter that is only ever
  `NULL` (its type has to be given with a `CAST`).
- The hold and the settlement were also run by themselves against PostgreSQL, up to 600
  requests with 30 at a time and from two processes at once, on a project with a hard and a
  soft budget and on one with two hard budgets. The counters matched the reservations and
  costs exactly, no hard limit was passed, no hold was left open, and nothing deadlocked.

### Not chosen

- **Not waiting for the commit** (`synchronous_commit = off`) would save the disk write of
  each commit, but a crash of PostgreSQL could then lose requests that were served.
- **Holding budgets in Redis**: ADR 0025 decided against it, and nothing here changes why.
