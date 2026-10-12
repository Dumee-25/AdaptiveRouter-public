# ADR 0003: httpx2 as the async HTTP client

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 3.3 names `httpx.AsyncClient` as the default transport. When the
dependencies were looked up, `httpx` had no stable release since 0.28.1
(December 2024), and Starlette 1.7's `TestClient` emits a deprecation warning
when used with `httpx`, asking for `httpx2` (maintained by the Pydantic
organisation, version 2.13.1).

## Decision

Use **`httpx2`**. It is the same API under a different module name
(`AsyncClient`, `Timeout`, `MockTransport`, the exception hierarchy). The
gateway's upstream client and the test client both use it.

## Consequences

- `respx`, which patches `httpx`, is not used. Tests inject
  `httpx2.MockTransport` through `create_app(upstream_transport=...)`, which
  needs no extra dependency.
- The surface used is small (client, timeouts, exceptions), so switching back
  to `httpx` would be a rename.
- The OpenAI and Anthropic SDKs depend on `httpx`. If Phase 1 uses them, both
  libraries will be in that service's tree. Hand-written adapters should keep
  using `httpx2`.
- The library is young. Re-check its release cadence when upgrading.
