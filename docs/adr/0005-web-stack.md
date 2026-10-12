# ADR 0005: Web stack and how the shell reads health

- Status: Accepted
- Date: 2026-10-12

## Context

Phase 0 needs a minimal Tenax shell that shows the real health of the gateway
and control API, fetched at runtime, with no charts, sample data or placeholder
numbers (SPEC.md section 0 item 6 and section 10.2).

## Decision

- **Next.js 16.4, App Router, TypeScript strict**, npm with a lockfile, ESLint,
  Prettier, Vitest. No UI library and no web fonts: a system font stack and
  one CSS file.
- **ESLint 9 and TypeScript 5**, although ESLint 10 and TypeScript 7 are
  current. `create-next-app` itself pins ESLint 9 and TypeScript 5; with
  TypeScript 7, `typescript-eslint` refuses to load, and with ESLint 10 npm
  reports invalid peer ranges for the plugins inside `eslint-config-next`.
  Revisit when `eslint-config-next` supports them.
- **Cache Components stay on** (the `create-next-app` default, and the only
  mode in the next major). The page is a static shell; the service status is an
  uncached async component behind `<Suspense>`, and `connection()` makes the
  read happen at request time.
- **Health is read on the web server**, not in the browser. The web server
  calls `GATEWAY_INTERNAL_URL` and `CONTROL_API_INTERNAL_URL` (runtime
  environment variables, not `NEXT_PUBLIC_`, so they are never baked into the
  build) over the Compose network. The browser needs no CORS access to the
  backends and never learns their addresses. A small client component calls
  `router.refresh()` every 5 seconds.
- States are `ok`, `unavailable` (the service answered "not ready") and
  `unreachable` (no usable answer). The request timeout is 4 s, deliberately
  longer than the 2 s and 2.5 s dependency probes inside the backends, so a
  slow "not ready" is not misreported as "unreachable".
- `GET /healthz` is the web server's own liveness (used by the Docker health
  check); `GET /api/status` returns the same data as the page, as JSON, for the
  smoke test.
- The image uses Next's `standalone` output and runs as the `node` user.

## Consequences

- The shell has no navigation. Links to Insights, Lab and Connect would be
  non-functional placeholders (SPEC.md section 11.1), so they wait for their phases.
- Next 16 differs from earlier majors. The framework's documentation ships in
  `node_modules/next/dist/docs/`; read it before changing web code.
