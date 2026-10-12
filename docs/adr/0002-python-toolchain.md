# ADR 0002: Python toolchain

- Status: Accepted
- Date: 2026-10-12

## Context

The defaults requested for Phase 0: Python 3.13, uv with a lockfile, ruff,
mypy or pyright in strict mode, pytest, and pinned base images.

## Decision

- **Python 3.13** (`requires-python = ">=3.13,<3.14"`), image
  `python:3.13.16-slim-trixie` (Debian stable, patch version pinned).
- **uv** with a committed `uv.lock` per service. Dockerfiles use
  `uv sync --frozen`. The uv version (0.12.18) is pinned in the Dockerfiles and
  in CI, and matches the version that produced the lockfiles; bump them together.
- **ruff** for lint and format. Rule sets: `E F W I B UP SIM RUF S PT ASYNC`,
  line length 100.
- **mypy** in `strict` mode with the Pydantic plugin, rather than pyright.
  Both are acceptable; mypy installs from PyPI into the same environment as the
  tests and needs no Node download.
- **pytest** for tests.
- Services are applications, so `[tool.uv] package = false`: dependencies are
  installed, the project itself is not.
- Dependency lower bounds are the versions current on 2026-10-12 (looked up,
  not assumed); the upper bound is the next major. `uv.lock` pins exact versions.

## Consequences

- Upgrades are deliberate: change the bound, `uv lock`, run the checks.
- `scripts/` (the task runner) is checked with the gateway's locked ruff and
  mypy, so it is held to the same bar as service code.
