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
| Load and failure | `uv run scripts/tasks.py up`, `uv run scripts/tasks.py load --failures --rate <the envelope's rate> --out load.json`, `uv run scripts/tasks.py down --volumes` | every check `ok`; figures recorded in [load tests](load-tests.md#results) |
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
| 2026-12-12 | `f3f7ab6` (Phase 7) | passed | no findings | `smoke --local-llm --down` on fresh volumes at `694bae2`: passed, 97 checks, `llama3.2:latest` | **13 of 14**: overhead p95 <= 75 ms fails at saturation (then the only steady phase) | passed: dev 35 tables / 34,661 rows, staging 35 / 86 | 10 of 10 | Phase 7 branch, before review |
| 2026-12-12 | `ec9a3ef` (Phase 7, after ADR 0042) | passed | no findings | `smoke --down` on fresh volumes: passed, 95 checks (the real-model check not repeated; the gateway's database access changed, not its upstream path) | 18 of 18 at `--rate 10` ([results](load-tests.md#results)) | not repeated (no schema change) | 10 of 10 | Phase 7 branch, before review |
| 2026-12-19 | `38dd6d3` (Phase 7, with the catalog cache, ADR 0043) | passed | no findings | `smoke --down` on fresh volumes: passed, 95 checks (the real-model check not repeated; the upstream path is unchanged) | 18 of 18 at `--rate 12` ([results](load-tests.md#results)) | not repeated (no schema change) | 10 of 10 | Phase 7 branch, before review |
| 2026-12-19 | `a75f65e` (Phase 7, one database timeout at most, ADR 0044) | passed | no findings | `smoke --down` on fresh volumes: passed, 95 checks (the real-model check not repeated; the upstream path is unchanged) | 19 of 19 at `--rate 12`, the new database-pause check included ([results](load-tests.md#results)) | not repeated (no schema change) | 10 of 10 | Phase 7 branch, before review |
| 2026-12-22 | `2df48a6` (after Phase 7: fewer round trips per request, ADR 0045) | passed | no findings | `smoke --down` on fresh volumes: passed, 96 checks (the real-model check not repeated; the upstream path is unchanged) | 19 of 19 at `--rate 12` and at `--rate 20`, the paced phase now 60 s ([results](load-tests.md#results)) | not repeated (no schema change) | not repeated | ADR 0045 branch, before review |
| 2026-12-22 | `1224eb0` (Phase 8) | passed | no findings | `smoke --down` on fresh volumes: passed, 104 checks (the real-model check not run: the owner asked for the mock only). A first run failed one new check, which named a wrong column | 19 of 19 at `--rate 12` ([results](load-tests.md#results)) | passed: dev 39 tables / 37,034 rows, staging 39 / 38 | 10 of 10 | Phase 8 branch, before review |
| 2026-12-25 | `993db49` (Phase 8 with ADR 0045 merged in) | passed | no findings | `smoke --down` on fresh volumes: passed, 105 checks (the real-model check not run: the owner asked for the mock only) | 19 of 19 at `--rate 12` and at `--rate 20` ([results](load-tests.md#results)) | not repeated (no schema change) | 10 of 10 | Phase 8 branch, before review |

The first record failed the overhead check because it was measured at saturation. ADR
0042 measures it at the pilot envelope's rate instead and made each request cheaper; the
second record passes. The third adds the catalog cache (ADR 0043): the hypothesis now
holds up to about 15 requests a second per gateway process, and the
[pilot envelope](pilot-envelope.md#how-much) supports 12. The fourth bounds a database
stall to one timeout per request (ADR 0044) and adds the check for it. Two earlier load
runs of a first version of that change failed the overhead check; that version was
replaced, and the 20 s paced phase was close enough to its threshold that one run could fail
on noise ([load tests](load-tests.md#results)). The fifth makes the request path cheaper
(ADR 0045), raises the supported rate to 20 a second per process and gives the paced phase a
full minute.
