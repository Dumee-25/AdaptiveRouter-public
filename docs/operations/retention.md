# Retention

What Tenax keeps, for how long, and how it is deleted. The decision is
[ADR 0039](../adr/0039-retention-of-request-metadata.md); Lab's sealed evaluation data is
[ADR 0031](../adr/0031-lab-evaluation-data.md).

## What is stored at all

| Data | Stored? | Kept |
|---|---|---|
| Prompts and responses of live traffic | **No**, never (there is no opt-in yet) | |
| Request metadata: the ledger row, routing decision, attempts, usage, cost, budget holds, shadow decisions, live shadow results and daily totals | Yes | `RETENTION_TRACE_DAYS` (90, at least 35) |
| Budget periods (running totals) | Yes | Kept; they are small and budgets depend on them |
| Sessions | Yes (a hash of the token) | Until `RETENTION_SESSION_DAYS` (30) after they end |
| Sign-in throttle counts | A hash of the address | Until their window passes (an hour at most) |
| Audit events | Yes (identifiers, never secrets or content) | For ever, unless `RETENTION_AUDIT_DAYS` (at least 365) |
| Evaluation sets (Lab) | Yes, sealed | Until the organization replaces or purges them |
| Policy canaries | The comparison as of the canary's end, numbers only | Kept |
| Lab runs and results | Numbers only | Kept; a link to a deleted trace stops resolving |
| Logs | No request content, no secrets | However long your log platform keeps them |
| Backups | Everything above, as of the backup | Until the backup itself expires ([backups](backups.md)) |

Provider-side retention is separate: an upstream provider may keep what it is sent under
its own terms. Tenax cannot promise otherwise (SPEC.md 13.3).

## Running it

The command runs in the control API image. Without `--apply` it only counts:

```bash
docker compose run --rm --no-deps control-api python -m app.retention
# dry run: nothing was deleted (add --apply to delete)
# would delete 1520 cost_observations
# would delete 1520 inference_requests
# ...

docker compose run --rm --no-deps control-api python -m app.retention --apply
```

`--batch-size N` sets how many requests are deleted per transaction (1000 by default).
Each applied run writes `retention.applied` to the audit log of every organization whose
traces it deleted, with the count and the cutoff.

### On a schedule

Run it once a day, at a quiet hour. In the staging stack it is the `retention` service,
started by `uv run scripts/tasks.py staging retention`; a host scheduler calls that
command (cron, a systemd timer, Windows Task Scheduler). On Kubernetes, a `CronJob` with
the control API image and `args: ["python", "-m", "app.retention", "--apply"]`.

## Changing a window

Set the variables on the control API service and the job (they read the same settings):

| Variable | Default | Allowed |
|---|---|---|
| `RETENTION_TRACE_DAYS` | 90 | 35 or more |
| `RETENTION_SESSION_DAYS` | 30 | 1 or more |
| `RETENTION_AUDIT_DAYS` | unset (keep) | 365 or more |

A shorter trace window shortens what Insights can show. A setting below its floor stops
the command with `error: invalid configuration: RETENTION_TRACE_DAYS`.

## Deleting one organization's data on request

There is no product feature for this yet. The procedure is in the
[runbooks](runbooks.md#an-organization-asks-for-its-data-to-be-deleted).
