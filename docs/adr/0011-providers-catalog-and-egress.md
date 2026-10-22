# ADR 0011: Provider contract, deployment catalog and egress

- Status: Accepted
- Date: 2026-10-12

## Context

Phase 1 needs a provider contract, "mock + first real provider", and a way to
say which upstreams exist, before the managed catalog (Phase 3) and the router
(Phase 2) are built. SPEC.md section 6.4 requires that a caller can never make
the gateway reach an arbitrary address.

## Decision

- **Contract.** `app/providers/base.py` defines the adapter protocol from
  SPEC.md section 6.2 with real types: capabilities, a normalised request,
  prepared provider-native requests, usage, streamed chunks and a classified
  `ProviderError`. Usage that a provider did not report is `unavailable`, not zero.
- **One adapter now: `openai_compatible`.** It covers Ollama, llama.cpp, vLLM and
  the bundled mock-llm. No cloud adapter is built: BYOK credentials arrive with
  Connect (Phase 3) and the second native provider is Phase 4.
- **"Mock provider" means deployments of `openai_compatible` pointed at
  mock-llm.** SPEC.md describes it both as in-process fixtures (section 6.3) and
  as an HTTP service (section 17.1). Running the fixtures over real HTTP and SSE
  exercises the parser, timeouts and disconnect handling, which in-process
  fixtures would not.
- **Catalog.** A JSON file (not YAML), validated at startup. Each deployment has
  an alias, provider type, base URL, upstream model, **declared** capabilities
  (anything undeclared is unsupported), per-deployment timeouts, and
  `api_key_env`, the *name* of the environment variable holding its credential.
  The timeout budget must satisfy `connect < first byte <= request deadline`
  (SPEC.md section 9.3). `tenax/auto` and `tenax/<task-class>` resolve to
  `default_alias` until the router exists (Phase 2).
  *Superseded in Phase 2:* `default_alias` is gone and the router chooses; each
  deployment now also declares the facts routing needs
  ([ADR 0016](0016-routing-in-the-gateway.md)). The egress, credential and
  timeout rules above are unchanged.
- **Egress.** Every upstream URL is checked at startup against a mandatory host
  allowlist (`UPSTREAM_ALLOWED_HOSTS`; empty permits nothing). Cloud metadata
  and link-local addresses are always refused, credentials in URLs are refused,
  redirects are never followed, and `UPSTREAM_REQUIRE_HTTPS` is for hosted use.
- **Real model.** The developer's own Ollama is reached at
  `host.docker.internal:11434` (alias `local`, `llama3.2:latest`). A 3.6 GB
  Compose-managed Ollama is not worth shipping while one is already installed.
  The check is opt-in (`smoke --local-llm`) and is not in CI, which has no Ollama.
- **Dev fixture aliases** (`mock-503`, `mock-stream-interrupt`, ...) exist only
  in `deployments.dev.json`. They let the smoke test drive each failure mode
  through the real gateway.

## Consequences

- A cold local model can take longer than the global 25 s deadline; the
  deployment carries its own `request_deadline_seconds` (found by the real-model
  check, which a mock would never have shown).
- DNS rebinding is not defended against: the allowlist is by host name and the
  URLs are operator-supplied. Tenant-supplied endpoints (Phase 3) need resolved
  address checks as well.
