# ADR 0044: A request waits out one database timeout at most

- Status: Accepted
- Date: 2026-12-19

## Context

The load test's database pause (`docker compose pause postgres` for a third of the phase)
showed a p99 of 7.3 s: requests already in flight when the database stopped answering
were held for about 7 s before they were answered. ADRs 0042 and 0043 recorded it as
follow-up work. Reproducing it with one request at a time (a 60 s pause) found two causes,
and a worse case than 7 s:

- **The timeouts added up.** After the upstream answered, the attempt record waited up to
  5 s (`CLEANUP_SECONDS`) and then the request's close waited up to 2 s
  (`ROUTING_STATE_TIMEOUT_SECONDS`). A stream's records are written after `[DONE]`, so its
  response ended 7.0 s after `[DONE]`. That is the 7 s the load test saw.
- **A timeout did not end the wait.** `asyncio.timeout` cancels the query, but the wait
  ends only when the cancellation has gone through psycopg, and psycopg 3.3 then asks the
  server to cancel the query (up to 5 s) and waits for the query to end (up to 5 s more)
  before it closes the connection. Against a stalled server, on a connection that was
  already open, a 2 s timeout held the caller for 12 s. A request whose attempt failed and
  whose record then timed out took 20.3 s to be refused, and a new request took 2 to 12 s,
  depending on which pooled connection it was given.

Nothing was served unrecorded: the hold was always after the request was recorded, or on
the way to refusing it.

## Decision

1. **A cancelled query closes its connection at once.** The gateway's pool makes its
   connections with `app.database.CloseOnCancelConnection`, a psycopg connection whose
   `wait` (which every statement goes through) closes the connection when a running query
   is cancelled, instead of asking the server to cancel it and waiting. That is what
   psycopg does itself once its 10 s are up. A timeout on a database call is then the most
   the caller waits. A query that is not cancelled runs exactly as before.
2. **A request waits out one database timeout.** Once one of a request's database calls
   has timed out, the database is taken to be stalled for the rest of that request
   (`AttemptRunner.database_timed_out`): its later attempt records and its close are not
   tried, and a budget reservation it still needs (for a fallback) is refused at once
   with the usual retryable `503`.
3. **Attempt records use the routing-state timeout** (2 s), like the request record, not
   5 s. `CLEANUP_SECONDS` now covers only releasing a deployment's slot in Redis.

The load test's database pause now checks that no request, served or refused, takes
longer than 3 s (one 2 s timeout plus 1 s for its other work).

### Not chosen: a task per database call

The first version ran every database call in a task of its own and stopped waiting at the
timeout, leaving psycopg's slow cancellation to finish in the background. It bounded the
waits just as well and did not depend on psycopg's internals, but each call then took two
more trips through the event loop. On the same stack, after the load test's warm-up, the
paced phase at 12 requests a second was slower than the old code in each of three
alternating pairs (2.6 ms on average), and the overhead check failed in both of its full
load runs. The connection fix leaves every query that is not cancelled on the old code;
the same comparison found no difference beyond the host's noise (0.9 ms on average,
mixed), and its full load run passed.

## Consequences

- Measured with one request at a time and a 60 s pause (`docs/operations/load-tests.md`):
  a stream's response ends 2.0 s after `[DONE]` (was 7.0), a request whose attempt
  failed is refused after 3.4 s (was 20.3), a new request after 2.0 s (was 2 to 12), and
  readiness answers in 4.0 s (two probes of 2 s each; was 4 to 14).
- The override copies the few lines of psycopg's `AsyncConnection.wait` that it replaces
  and calls `psycopg.waiting.wait_async`. A test fails if psycopg's `wait` changes its
  signature; a psycopg upgrade must re-read `wait` and re-run the load test's database
  pause, which checks the behaviour against a real server.
- A query cancelled on a healthy server (a lock wait past 2 s, say) is no longer cancelled
  on the server: its connection is closed, and PostgreSQL rolls the transaction back when
  it next finds the client gone. Nothing it did is committed. The pool opens a new
  connection in its place. (Since ADR 0045 most writes are single statements without a
  transaction around them, and one that had reached the server may be committed after all.)
- A request caught by a stall is left `in_progress`, without its attempt records, as any
  request the database lost already was (Insights: `REQUESTS_STUCK`). Its budget hold
  expires and is reconciled at its upper bound (ADR 0025), so spend is over-counted,
  never under-counted.
- If a single write times out while the database is otherwise healthy (a lock wait, an
  exhausted pool), the rest of that request's records are skipped and a fallback that
  needs a reservation is refused. Under the pilot envelope's load a write takes
  milliseconds against a 2 s limit, and a fallback would have needed the same database.
- Timeouts on Redis are unchanged: redis-py closes the connection when cancelled, without
  a round trip, so `asyncio.timeout` already bounds them. A Redis that stalls rather than
  stops has not been measured.
