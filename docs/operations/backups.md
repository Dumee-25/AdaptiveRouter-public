# Backups and restore

Everything durable is in PostgreSQL: identities, organizations, the catalog, sealed
provider credentials, keys (hashes), policies, budgets, the request ledger, decisions,
Lab runs and sealed evaluation items, and the audit log. Redis holds only short-lived
coordination state (rate counters, leases, circuit breakers) and is not backed up:
losing it resets those, never spend (ADR 0024). The web app and the gateway hold no
state.

## What a backup cannot restore on its own

| Needed to use a restored database | Where it is | Without it |
|---|---|---|
| The gateway's credential private key (`CREDENTIAL_PRIVATE_KEYS`) | The gateway's secret store, never the database | Every provider credential must be entered again |
| The Lab worker's private key (`LAB_DATA_PRIVATE_KEYS`) | The worker's secret store | Evaluation sets must be uploaded again |
| The database passwords and the internal token | The secret store | Set new ones (`app.db_roles` re-applies the gateway's) |

So back up the secret store separately, with its own access control. Keeping the private
keys out of the database dump is deliberate: a stolen dump does not open credentials.

## Taking a backup

```bash
uv run scripts/tasks.py backup            # the development stack
uv run scripts/tasks.py backup --staging  # the staging stack
```

This runs `pg_dump -Fc` inside the PostgreSQL container (one consistent snapshot, no
downtime, the gateway keeps serving) and writes `backups/tenax-<env>-<UTC time>.dump`
plus a `.sha256` file. `backups/` is git-ignored.

A dump contains password hashes, session hashes and sealed credentials. **Store it
encrypted and access-controlled** like the database itself, outside the machine it came
from. For a pilot: daily, keep 14 days, plus one taken before every migration.

On a managed PostgreSQL service, use its point-in-time recovery instead and keep this as
the portable logical backup.

## Proving a backup restores

```bash
uv run scripts/tasks.py restore-drill                 # takes a fresh dump, then restores it
uv run scripts/tasks.py restore-drill --file backups/tenax-dev-....dump
uv run scripts/tasks.py restore-drill --staging
```

The drill starts a throwaway PostgreSQL container of the same image (nothing published,
random password), creates the cluster-wide role the dump refers to (`tenax_gateway`),
restores with `pg_restore --exit-on-error`, and fails unless:

- the dump matches its SHA-256;
- the restore finished without an error;
- the schema is at the source's Alembic revision;
- every table exists, with the same number of rows as the source (run it while the
  stack is quiet, since the source is counted live);
- the policy-version immutability trigger is back;
- the gateway role's grants came back as they were (it can read `deployments`, not
  `users`).

It prints the dump size, the restore time and the row count, then removes the container.
Run it after every backup schedule change and at least monthly; record the result in the
release checklist.

## Restoring for real

1. Stop writers: `docker compose stop gateway control-api lab-worker web` (or scale
   them to zero).
2. Restore into an empty database of the same PostgreSQL major version:
   ```bash
   createdb -U tenax tenax_restored
   psql -U tenax -d tenax_restored -c "CREATE ROLE tenax_gateway NOLOGIN"  # if the cluster is new
   pg_restore -U tenax -d tenax_restored --exit-on-error tenax-....dump
   ```
   then point `DATABASE_URL` at it, or rename the databases.
3. Run the migrate job (`alembic upgrade head && python -m app.db_roles`): it is a no-op on
   a current schema and gives the gateway role its password again.
4. Start the services and check `/health/ready` on each, then send one request with a
   known key.
5. Anything written after the backup is gone: requests (and their spend) since then are
   not in the ledger, so budget periods may under-count until they roll over. Note the
   backup's time in the incident record.

## Measured

2026-12-12, on the development machine described in [load tests](load-tests.md#results):

| Stack | Dump | Backup | Restore | Revision | Tables | Rows compared |
|---|---|---|---|---|---|---|
| Development, after a smoke run and a load test | 2.5 MB | 1.0 s | 1.8 s | `0010` | 35 | 34,661 |
| Staging, after its check | 114 KB | 0.6 s | 0.8 s | `0010` | 35 | 86 |

Both drills passed: every table's row count matched the source. A pilot database grows
with its traffic (the ledger keeps 30 days by default, [retention](retention.md)), so time
the drill on the pilot's own data before relying on a restore time.
