# ADR 0008: Checked-in OpenAPI baselines with a drift test

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 11.2 requires the OpenAPI schema to be generated and checked in
tests. Phase 0 requires the generated documents for the gateway and control API
to be checked in, with a test that fails if they drift from the code.

## Decision

- Baselines live in `packages/schemas/openapi/` (`gateway.openapi.json`,
  `control-api.openapi.json`), the shared-contracts location in section 3.4.
- Each service exposes `app/openapi_export.py` with a `render()` that produces
  the exact text of the baseline (sorted keys, two-space indent, trailing
  newline, UTF-8, LF). `python -m app.openapi_export` prints it.
- Each service has `tests/test_openapi.py`, which fails if `render()` differs
  from the file. The failure message names the fix:
  `uv run scripts/tasks.py openapi`, then commit the result.
- `uv run scripts/tasks.py openapi` regenerates both files and writes bytes
  directly, so no shell redirection or newline translation is involved.
  `openapi --check` runs only the drift tests.
- The gateway strips FastAPI's automatic `422 HTTPValidationError`
  documentation: the gateway never returns it, and publishing it would document
  a contract it does not honour. Validation failures are the documented 400
  error envelope.
- `render()` pins the settings that shape the document (`APP_ENV=development`),
  so the baseline does not depend on the developer's environment.

## Consequences

- An intentional API change is a two-step commit: the code and the regenerated
  baseline together. A dependency upgrade that changes the generated schema is
  also caught and reviewed.
- The mock upstream's OpenAPI is not baselined; it is a development tool, not a
  contract.
