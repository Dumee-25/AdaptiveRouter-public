# ADR 0004: A standard-library task runner, shared by CI

- Status: Accepted
- Date: 2026-10-12

## Context

The development machine is Windows with PowerShell. `make` and `pnpm` are not
installed and global tools should not be required. Commands (up, down, smoke,
lint, typecheck, test, migrate) must work from PowerShell with only Docker,
Python/uv, Node/npm and git.

## Decision

- `scripts/tasks.py` is a standard-library-only Python script, run as
  `uv run scripts/tasks.py <task>`. It resolves `uv`, `npm` and `docker` with
  `shutil.which` and passes argument lists, never a shell string, so it behaves
  the same in PowerShell, Git Bash and CI.
- `scripts/smoke.py` holds the stack smoke test and is called by the `smoke`
  task. It uses an `expect` helper instead of `assert` so it still runs under
  `python -O`.
- CI (`.github/workflows/ci.yml`) calls the same tasks, so a green local
  `check` predicts a green CI run. GitHub Actions are pinned to commit SHAs.
- CI has two jobs: static checks and tests, and the Compose smoke test. The
  smoke test runs on every push and pull request, because it is the Phase 0
  gate.
- Rejected: PowerShell scripts (not portable to CI and Linux), npm scripts at
  the root (a Node manifest for a repo that is half Python), a Makefile (not
  installed on the target machine).

## Consequences

- One more Python file to maintain, but it is linted and type-checked with the
  same strict settings as the services.
- A developer needs `uv` for everything, including the smoke test.
