# Release checklist

Run before tagging a release and before upgrading a pilot. Every line is a command whose
result is recorded, or a document that must be current. A release ships only when every
line passes; a line that cannot be run is a stop, not a skip.

## 1. Code

| Check | Command | Passes when |
|---|---|---|
| Lint, format, types, tests, OpenAPI drift | `uv run scripts/tasks.py check` | exit 0 |
| Dependency and secret scan | `uv run scripts/tasks.py scan` | "no findings" |
| CI on the release commit | GitHub Actions: checks, scan, smoke | all green |

## 2. The stack

| Check | Command | Passes when |
|---|---|---|
| End to end, fresh data | `uv run scripts/tasks.py down --volumes`, then `uv run scripts/tasks.py smoke --local-llm --down` | "smoke test passed" (the local model needs Ollama; without it, `smoke --down` and say so) |
| Load and failure | `uv run scripts/tasks.py up`, `uv run scripts/tasks.py load --failures --out load.json`, `uv run scripts/tasks.py down --volumes` | every check `ok`; figures recorded in [load tests](load-tests.md#results) |
| Backup restores | `uv run scripts/tasks.py up`, `uv run scripts/tasks.py restore-drill` | the drill's report, recorded below |
| Production shape | `uv run scripts/tasks.py staging init` (once), `staging up`, `staging check`, `staging down --volumes` | "staging check: N of N passed" |

## 3. Upgrading a pilot

1. Read the [changelog](../../CHANGELOG.md) for the versions in between, especially
   anything under "Operators must".
2. `uv run scripts/tasks.py backup --staging`, and keep that dump until the upgrade is
   accepted.
3. Pull the release, `staging up` (it runs the migrate job before the services start).
4. `staging check`, then one request from each pilot organization's own key if they
   agree.
5. Rolling back: the previous release's images, and if the migration changed the schema,
   restore the dump taken in step 2 ([backups](backups.md#restoring-for-real)).

## 4. Documents

- [ ] [CHANGELOG.md](../../CHANGELOG.md) lists the release, with breaking changes and what
      operators must do.
- [ ] OpenAPI baselines are regenerated and committed (`tasks.py openapi`), and the API docs
      describe every change.
- [ ] New settings are in the [environment reference](environment.md).
- [ ] The [pilot envelope](pilot-envelope.md) and [threat model](threat-model.md) still say
      what is true.
- [ ] Every significant decision has an ADR.

## Record

| Date | Commit | check | scan | smoke | load | restore drill | staging check | By |
|---|---|---|---|---|---|---|---|---|
| 2026-12-12 | `f3f7ab6` (Phase 7) | passed | no findings | passed, 95 checks, **without the local model** (not run: the host GPU was in use) | **13 of 14**: overhead p95 <= 75 ms fails at saturation ([results](load-tests.md#results)) | passed: dev 35 tables / 34,661 rows, staging 35 / 86 | 10 of 10 | Phase 7 branch, before review |

The first record does not pass in full: the real-model smoke check was not run, and the
gateway's overhead target is not met under concurrent load. The
[pilot envelope](pilot-envelope.md#how-much) limits the load accordingly; both are open
items for the pilot's go-ahead.
