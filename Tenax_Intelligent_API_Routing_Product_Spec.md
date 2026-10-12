# TENAX
## Intelligent API Routing & Optimization Platform

**Canonical product and engineering specification**  
**Version:** 2.1 (corrected product direction, plus seven adopted refinements; see "Changes in v2.1")  
**Date:** 2026-10-12  
**Status:** Build-ready blueprint; technical assumptions must be validated during implementation  
**Audience:** Coding agents, software engineers, product designers, technical founders  
**Customer-facing brand:** **Tenax** (working name; trademark/domain clearance required)  
**Core optimization engine:** **AdaptiveRouter**  
**Modules:** **Tenax Insights**, **Tenax Lab**, **Tenax Connect**

> **READ THIS FIRST — PRODUCT BOUNDARY**  
> Tenax is an **intelligent AI model/API routing gateway**. It receives API requests from applications, evaluates eligible upstream models/providers/services, selects a route based on constraints and business objectives, executes the upstream call, returns a normalized response, and observes outcomes. **It is NOT a warehouse management system, order fulfillment platform, ERP, staff allocation system, or general business operations dashboard.** The previous warehouse-focused specification is obsolete and must not be used to implement Tenax.

---

## Changes in v2.1 (adopted refinements)

Seven refinements were added to v2.0. This table is an index; the sections it points to are authoritative.

| # | Refinement | Where specified |
|---|---|---|
| 1 | **Quality gate:** quality is a pass/fail eligibility rule built from customer-labeled examples, so the router picks the cheapest model that passed | §2.1, §7.2, §7.8, §9.2, §9.3, §10.7, §12.1, §13.3, §15.3, §19 |
| 2 | **Observe mode:** serve traffic with a fixed model while recording what a candidate policy would have chosen, with no extra upstream calls | §2.1, §7.10, §9.1, §10.3, §10.6, §12.1, §19 |
| 3 | **Decision margin:** each decision records the runner-up and what change would have flipped the result | §7.7, §10.6, §12.1 |
| 4 | **Task class in the model name:** `tenax/<task-class>` (for example `tenax/classify`) is the primary way to declare a task class | §2.1, §4, §5.1, §5.3, §5.4 |
| 5 | **Local models in the MVP and the demo:** the OpenAI-compatible local adapter is required, not optional | §0, §2.1, §4, §6.3, §7.4, §17.1, §19 |
| 6 | **Build order:** AdaptiveRouter v1 is built before multitenancy and Tenax Connect | §19, §23 |
| 7 | **Output-token estimate rule:** a rolling average for scoring and a `max_tokens` upper bound for budget reservation | §7.4, §9.2, §14.2 |

---

## 0. Executive instruction for coding agents

Build **a real working API gateway and its control plane**, not a frontend demonstration, static charts, or an LLM chatbot.

1. **Read this entire document first.** If working in an existing repo, inspect it before coding. Preserve compatible functionality and migrate incompatible pieces deliberately.
2. Prioritize this end-to-end path: **create tenant → configure provider → publish route policy → issue request to Tenax API → choose eligible upstream → proxy response → record trace/usage → view in Insights → test in Lab**.
3. The **gateway hot path** is the product. Build and test it before polishing admin pages. The control plane must be functional, but it must not impede request throughput.
4. First-class MVP: **LLM text/chat inference routing** across at least two real provider adapters, one OpenAI-compatible local endpoint adapter, plus one deterministic mock adapter; non-streaming and streaming; cost/latency/reliability-aware routing; robust fallback; virtual API keys; budgets; traces; dashboards; replay/experiments.
5. Architecture must permit future pluggable HTTP API/service routing **without** falsely promising it in the MVP. Provider and capability adapters remain modular.
6. No fabricated benchmarks, invented model capabilities, unverified pricing, simulated 'live' traffic, or claims of quality improvements without measured evaluation.
7. Use configuration and typed policy schemas; **never** evaluate customer-provided Python/JavaScript or allow arbitrary upstream URLs through the inference endpoint.
8. Default to **no prompt/response body retention**. Keep secrets encrypted, control metadata access by tenant, and honor upstream data-handling realities.
9. Implementation is phased. At each phase deliver working code, tests, migration, example configuration, commands to run, and a list of limitations. Do not claim a phase complete without running its checks.
10. When blocked by missing paid API credentials, use the mock provider and contract tests; keep production provider integrations feature-gated and document verification requirements.

### Non-negotiable definition of success

A developer changes one API base URL and API key, sends a supported request with `model: "tenax/auto"`, and receives a valid response from the **most appropriate eligible upstream** under an auditable policy. An engineering or finance operator can see **why that route was selected**, its **cost and latency**, and its **failure/fallback sequence**, then compare strategies in a safe laboratory environment.

---

## 1. Product thesis and business positioning

### 1.1 What is Tenax?

**Tenax is the intelligent routing and control layer between applications and AI/API providers.** It is a multi-tenant gateway that helps teams avoid hard-coding provider selection into application logic. Applications integrate with a stable API. Tenax manages provider credentials, capabilities, budget policies, latency and reliability signals, routing choices, fallback handling, and execution telemetry.

**Positioning:** *One API. Smarter routing. Measurable control.*  
**Brand promise:** *Intelligence behind every decision.*  
**Supporting line:** *Built to decide. Engineered to deliver.*

The business sells **reliability, governance, flexibility, visibility, and empirically validated cost/performance improvement**. Its algorithms are a means to that end, not the pitch.

### 1.2 The customer problem

A SaaS or engineering team uses several AI endpoints: one may be quick and inexpensive, another better at structured output, another better at reasoning, another local for restricted data, and another temporarily rate-limited or unavailable. Hard-coded routing leads to:

- Duplicated provider integrations and switching logic.
- Vendor lock-in and difficult model upgrades.
- Unpredictable spend, unclear usage attribution, and weak budget enforcement.
- Latency spikes and availability gaps when one provider degrades.
- Overpaying for easy tasks or under-serving complex tasks.
- Poor traceability: *why did this request go to that model?*
- Fragile streaming/tool-call behavior when changing providers.
- Quality improvements asserted from intuition rather than systematic evaluation.

### 1.3 Primary buyers and users

| Persona | Business outcome | Critical workflow |
|---|---|---|
| CTO / head of engineering | Vendor flexibility, service resilience, predictable spend | Set approved providers and organization policy |
| AI platform engineer | Unified integration, debugging, low integration overhead | Configure routes, inspect attempts, diagnose failures |
| Product engineering team | Consistent quality/latency for each task | Call one API with task hints and routing policy |
| Finance / engineering manager | Budget visibility, unit economics | Review spend, budgets, baseline estimates |
| Security / compliance lead | Access controls, provider allowlists, data handling | Govern regions, secrets, retention, and audit trails |

**Initial target:** Small and mid-sized companies already sending meaningful AI inference traffic through more than one model/provider, or preparing to do so. Do not build for generic warehouse managers.

### 1.4 First commercial use cases

1. **Customer-support AI:** short classification to a fast/low-cost model; nuanced escalations to a higher-capability model.
2. **Coding assistant backends:** specialized code requests routed only to compatible models, with p95 latency and cost controls.
3. **Document extraction:** strict JSON/structured-output capability filtering and fallback if an upstream is unhealthy.
4. **Enterprise internal AI:** team budgets, allowed-provider policies, routing decisions and auditable usage.
5. **Hybrid inference:** route eligible work to locally deployed OpenAI-compatible endpoints; use a cloud provider if approved and necessary.

### 1.5 Competitive reality and differentiation

AI gateways and model routers **already exist** (for example, LiteLLM provides unified models, budgets, routing/fallbacks and usage tracking). Tenax must not market ordinary proxy features as uniquely invented. The differentiation to test is **workload-aware, explainable, risk-bounded optimization with trustworthy evaluation** rather than merely a provider switchboard.

**Testable differentiators:**

- An interpretable routing decision for **each** inference, with constraints, candidates, feature values, versions and fallback events.
- Task-specific quality signals with explicit confidence levels, not global unsupported claims that “Model A is best.”
- Route policy simulation and historical evaluation against fixed-model or cheapest-eligible baselines.
- Cost/performance/availability optimization with hard governance constraints and safe degradation.
- Consistent developer experience and low incremental gateway overhead.

**Do not** claim Tenax beats existing gateways until head-to-head benchmarks support that claim.

### 1.6 Business model / commercialization

MVP supports **bring-your-own-provider-key (BYOK)** and Tenax-managed virtual gateway API keys. No resale of provider capacity is required. Future Tenax subscription can meter **gateway requests, organization seats, connected endpoints, analytics retention, experiments and advanced routing**, with published plan entitlements later. Separate **upstream spend** from any **Tenax fee**. Do not build real payment processing in MVP; build usage meters and entitlements so pricing can be added.

### 1.7 Product success metrics

- Gateway adoption: connected applications and successfully completed proxy calls.
- Reliability: request success rate, failover success, upstream errors by provider/model.
- Performance: routing-decision overhead, time to first byte (TTFB), end-to-end duration, p50/p95/p99.
- Economics: estimated/observed upstream cost, cost per successful request, budget violations prevented.
- Quality: externally labeled task success/quality with sample size and confidence, where available.
- Usability: time to first successful integration, policy setup time, incident resolution time.
- Comparative benefit: measured improvement versus a **declared baseline**, not fabricated "money saved".

---

## 2. Scope and release boundaries

### 2.1 MVP (must build)

- Multi-tenant organizations, projects, memberships, and gateway virtual keys.
- Unified **OpenAI-style Chat Completions-compatible surface** for a documented supported subset.
- `model: "tenax/auto"` virtual model alias, task-class aliases of the form `tenax/<task-class>` (§5.4), and explicit approved model aliases.
- Text-in/text-out; optional system/developer messages supported where adapter semantics allow.
- Streaming via Server-Sent Events (SSE), including disconnect handling.
- Two functional **native provider adapters** (OpenAI and Anthropic) with capability-aware request/response translation, plus a deterministic local **mock** adapter.
- Generic OpenAI-compatible local endpoint adapter (e.g. a local inference server such as Ollama), secured to an admin allowlist; can share transport code with OpenAI adapter. Required in the MVP because the flagship demo uses a local model (§4).
- Provider credentials, endpoint/model catalog, capability flags, task hints, per-project model allowlist.
- Hard constraint checks for capabilities, data region, budgets, maximum expected cost, timeouts and model eligibility.
- Deterministic selection: lowest estimated cost, lowest predicted latency, weighted objective policy, fixed-model policy.
- **Quality gate (minimal):** customer-uploaded labeled example sets per task class, deterministic scoring only (exact match or schema validity), and pass/fail deployment eligibility enforced as a hard constraint (§7.8).
- **Observe mode:** serve traffic under a `fixed` policy while recording what a candidate policy would have selected, with no additional upstream calls (§7.10).
- Dynamic health filtering, bounded retries, circuit breaking, pre-stream fallback and honest partial-stream error handling.
- Request, attempt, routing explanation with decision margin (§7.7), usage/cost telemetry (metadata by default).
- Tenax **Insights** usage/latency/cost/availability UI; **Lab** benchmark, comparison and reproducible synthetic test; **Connect** provider management.
- Versioned policies with draft/validation/publish/rollback, secure virtual keys, rate limits and project budgets.
- OpenAPI docs, curl and Python/TypeScript integration examples, unit/integration/E2E and load tests.

### 2.2 Post-MVP / v1.x

- Provider adapter for Gemini; embeddings endpoint; optional OpenAI Responses compatibility after contract analysis.
- JSON-schema/tool-calling compatibility where reliably supported and tested per provider.
- Broader offline quality evaluation (rubric- or human-graded) and shadow tests that make extra upstream calls; customer feedback ingestion. The minimal quality gate and decision-only observe mode are already in the MVP (§2.1).
- Advanced predictable multi-key load balancing, model outage/price alerts, provider spend reconciliation.
- Contextual bandits only when trustworthy feedback/propensity logging exists.
- Organization SSO, self-hosting documentation, enterprise secret-manager integrations.

### 2.3 Later exploration, not promised now

- Arbitrary enterprise HTTP API/service/function routing with declarative adapters.
- Agent and workflow orchestration; tool execution, multi-step planning.
- Multimodal audio/video/image generation proxying beyond a carefully defined supported subset.
- Global edge proxy infrastructure; service mesh; model hosting; SLA-backed enterprise offering.
- Automatic prompt rewriting, complex semantic caching, autonomous model retraining.

### 2.4 Explicitly out of scope

**NO** warehouse management, inventory, logistics fulfillment, employee scheduling, ERP, business-process approval routing, chat consumer app, or general-purpose chatbot product. Tenax's "business focus" means **selling intelligent API infrastructure to businesses**, not replacing the API gateway with a different product.

---

## 3. Product architecture and terminology

### 3.1 Core concepts

| Term | Definition |
|---|---|
| **Organization / tenant** | Security and billing boundary |
| **Project** | App/environment boundary with its own keys, budgets, default policies |
| **Provider** | Upstream vendor/system: OpenAI, Anthropic, local OpenAI-compatible provider |
| **Deployment** | Configured callable upstream model endpoint, credential reference and region |
| **Model alias** | Stable client-facing name mapped to one/more deployments |
| **Capability profile** | Validated features: chat, streaming, JSON mode, tools, context size, region, etc. |
| **Task class** | Optional customer-declared or inferred workload category: summarize, classify, extract, code, general |
| **Routing policy** | Versioned rules, hard constraints, scoring strategy and fallback settings |
| **Quality gate** | Policy rule that makes a deployment eligible for a task class only if it passed a labeled evaluation set |
| **Shadow policy** | Policy evaluated in observe mode to record what it would have selected; it never changes the served route |
| **Decision margin** | Recorded gap between the selected candidate and the runner-up, with what would have flipped the result |
| **Request** | One incoming client inference operation |
| **Attempt** | One actual upstream call; one request can have multiple attempts |
| **Decision** | Candidate evaluation and chosen primary route prior to dispatch |
| **Outcome** | Provider status, duration, usage, cost and optional external quality feedback |
| **Virtual key** | Credential to call Tenax on behalf of a project; NOT the upstream provider key |
| **Insights** | Monitoring, attribution, analytics and routing explanations |
| **Lab** | Simulations, historical replay, benchmark and safe experiments |
| **Connect** | Provider configurations, encrypted credentials, deployment catalog, health checks |
| **AdaptiveRouter** | Core policy/eligibility/scoring/selection engine in Tenax |

### 3.2 Request path: data plane vs control plane

```mermaid
flowchart TB
    A[Customer application / SDK] --> G[Tenax Gateway API]
    G --> K[Auth, quota and project context]
    K --> V[Request validation and capability detection]
    V --> R[AdaptiveRouter]
    P[(Cached published policies)] --> R
    H[(Health / performance state)] --> R
    C[(Deployment capability catalog)] --> R
    R --> E[Execution / fallback coordinator]
    E --> O[OpenAI adapter]
    E --> N[Anthropic adapter]
    E --> L[Local/mock adapter]
    O --> X[Unified response / SSE]
    N --> X
    L --> X
    X --> A
    E -. async events .-> Q[Telemetry pipeline]
    Q --> DB[(PostgreSQL / analytics)]
    UI[Tenax web control plane] --> CP[Management API]
    CP --> DB
    CP --> P
```

**Data plane:** accept request, validate, choose, proxy, stream, fail over safely, meter.  
**Control plane:** configure organizations, providers, policies, keys, budgets, view usage and experiments.

**Critical architectural rule:** A slow dashboard query must never block the inference data plane. Use a cached policy snapshot on the hot path and asynchronous nonblocking telemetry where practical. Do not put Celery/Redis worker queues in the synchronous inference round trip unless the contract explicitly requires async jobs.

### 3.3 Suggested technology stack

| Layer | Default choice | Notes |
|---|---|---|
| Control-plane frontend | Next.js + TypeScript | App Router, accessible design system |
| API/data-plane gateway | Python FastAPI / Starlette (ASGI) | Async HTTP client and true SSE pass-through |
| Provider transports | `httpx.AsyncClient` or tested SDK transports | Async connection pooling, timeout budgets, cancellation |
| Domain validation | Pydantic v2 | Strict, versioned schemas |
| Persistence | PostgreSQL + SQLAlchemy 2 + Alembic | No runtime schema auto-creation |
| Cached policies / rate limits | Redis | Tenant-scoped keys, atomic quota checks |
| Telemetry processing | Lightweight async event queue / worker | No mandatory worker dependency on critical proxy success |
| Frontend queries | TanStack Query | Typed OpenAPI client where possible |
| Monitoring | OpenTelemetry + Prometheus + Grafana (optional) | Metadata-safe, cost-aware sampling |
| Testing | pytest, respx/httpx mocks, Playwright, load harness | Deterministic upstream fixtures |
| Local development | Docker Compose | App, gateway, db, redis, mock upstream, optional worker |

Python is acceptable for an MVP gateway if measured throughput and backpressure stay within requirements. Do **not** assume scalability from language choice; benchmark. Consider Go/Rust gateway extraction **only after** profiling demonstrates the need.

### 3.4 Repo layout

```text
 tenax/
   README.md
   SPEC.md
   AGENTS.md
   .env.example
   docker-compose.yml
   infra/
   apps/
     web/                      # Tenax control plane
   services/
     gateway/
       app/
         main.py
         api/v1/
         auth/
         request_validation/
         routing/              # AdaptiveRouter
           candidate_filter.py
           scoring.py
           policies.py
           feature_extraction.py
           explain.py
         providers/
           base.py
           openai.py
           anthropic.py
           openai_compatible.py
           mock.py
         execution/
           dispatcher.py
           retry.py
           fallback.py
           stream.py
         metering/
         telemetry/
         security/
       tests/
     control_api/
       app/
         organizations/
         projects/
         keys/
         policies/
         catalog/
         integrations/
         insights/
         lab/
         audit/
       migrations/
       tests/
     worker/
   packages/
     schemas/                  # Shared OpenAPI/JSON schema contracts
     sdk-python/               # Optional thin SDK/example
     sdk-typescript/           # Optional thin SDK/example
   docs/
     architecture/
     api/
     operations/
     security/
     experiments/
```

The gateway and control API may share a codebase and deploy as separate ASGI entry points, or remain a modular monolith for local simplicity. Avoid duplicating auth and data schemas; prefer clear process boundaries over premature microservices.

---

## 4. End-to-end example — the flagship product demo

**Scenario:** A customer-support SaaS processes 1,000 mixed-complexity user requests through Tenax. Its production app integrates with Tenax once.

1. Owner creates `Support Production` project in Tenax.
2. Admin connects two actual providers using BYOK and one local OpenAI-compatible provider (for example a model served by Ollama).
3. Admin registers a model deployment catalog with verified capability flags and pricing versions.
4. Admin creates virtual key `tx_live_...`, restricted to the project.
5. Admin publishes `Balanced Support` policy: model allowlist; prefer low cost for easy tasks, high reliability for escalations; max budget and response-time constraints; pre-stream failover allowed.
6. Application POSTs to `https://<tenax-host>/v1/chat/completions` with `model: "tenax/classify"`, or `model: "tenax/auto"` when no task class is declared.
7. Gateway validates key, quotas, request syntax and capability requirements.
8. AdaptiveRouter filters candidates, scores surviving deployments, records why it chose one and which backups are eligible.
9. Execution coordinator sends a provider-native request, translates the response, streams it if requested, records errors/fallbacks.
10. App receives a documented Chat Completions-compatible response.
11. Tenax Insights shows project usage, cost attribution, p95 TTFB, errors, provider distribution and a trace for this request.
12. Tenax Lab compares this policy to fixed-provider, lowest-cost, and latency-first baselines using controlled and reproducible workloads.

**What the 60-second demo must show:** change one client `base_url`, send 3 visibly different workloads, show different eligible choices and reasons (with a local deployment among the candidates so the cost contrast with cloud deployments is visible), make one mock provider fail, observe automatic failover, open Insights and compare traces. The demo must also run with only the local and mock adapters when no paid provider credentials are available. Any model-quality claims require real evaluation evidence.

---

## 5. Customer-facing gateway API

### 5.1 Compatibility promise (be precise)

MVP exposes a **documented compatible subset**, not "100% OpenAI API compatibility." The **Chat Completions request/response shapes** are the default public contract for chat/text workloads. Some provider-specific features cannot be safely translated. Reject unsupported features with actionable errors instead of silently discarding them.

**Required gateway endpoint:** `POST /v1/chat/completions`  
**Recommended discovery endpoint:** `GET /v1/models` (show only permitted virtual aliases, including permitted `tenax/<task-class>` aliases, and capabilities)  
**Health endpoints:** `GET /health/live`, `GET /health/ready` (do not leak provider key/configuration).

Maintain separate `/api/v1/...` management endpoints. Do not mix management tokens with data-plane virtual API keys.

### 5.2 Request example

```bash
curl https://localhost:8443/v1/chat/completions \
  -H "Authorization: Bearer $TENAX_API_KEY" \
  -H "Content-Type: application/json" \
  -H "x-tenax-task-class: summarize" \
  -H "x-tenax-policy: balanced" \
  -d '{
    "model": "tenax/auto",
    "messages": [
      {"role":"system","content":"Be concise."},
      {"role":"user","content":"Summarize this short text..."}
    ],
    "max_tokens": 300,
    "stream": false
  }'
```

`x-tenax-task-class` and `x-tenax-policy` are **optional** and must be validated against authorized project configuration; client-supplied headers must never bypass hard tenant constraints. `max_tokens` is supported only when the selected adapter/model supports a well-defined translation.

### 5.3 Python example (OpenAI-style SDK)

```python
from openai import OpenAI

client = OpenAI(
    api_key="YOUR_TENAX_VIRTUAL_KEY",
    base_url="https://your-tenax-host/v1",
)
response = client.chat.completions.create(
    model="tenax/classify",
    messages=[{"role": "user", "content": "Classify this support message."}],
)
print(response.choices[0].message.content)
```

The task class is carried in the model name, so the client needs no custom header. This is an **illustrative client integration**. Pin and test supported SDK versions against Tenax's compatibility suite. A provider-native streaming format may differ and must be normalized by the adapter.

### 5.4 Request semantics

| Field/header | MVP behavior |
|---|---|
| `model: "tenax/auto"` | Route within permitted project candidates under published policy; task class is `general` unless the header below sets one |
| `model: "tenax/<task-class>"` | Same as `tenax/auto` with the task class declared in the model name, for example `tenax/classify`. This is the primary way to declare a task class. The class must be on the project's validated whitelist; an unknown class returns `UNKNOWN_MODEL_ALIAS`. `auto` is reserved and cannot be a task-class name |
| Explicit model alias | Restrict to that alias' mapped deployments, still enforce auth/capabilities/budgets |
| `messages` | Validate role/content types; support text-only subset first |
| `stream` | `false` JSON or `true` SSE |
| `temperature`, `top_p` | Capability-aware pass-through when valid; do not silently transform semantics |
| `max_tokens` | Validate target support and exact adapter mapping; aliases documented |
| `tools`, `tool_choice` | **Not MVP** unless adapter contracts & test coverage are completed; return `UNSUPPORTED_FEATURE` rather than drop |
| `response_format` JSON schema | **Not MVP** without validated capability/contract |
| Image/audio/video content | **Not MVP**; explicit unsupported modality error |
| `x-tenax-task-class` | Optional alternative to the model-name form; validated whitelist. If the header and a `tenax/<task-class>` model name are both present and disagree, reject with `INVALID_REQUEST` |
| `x-tenax-policy` | Optional authorized published policy alias; otherwise project default |
| `x-tenax-request-id` | Client correlation, sanitized/max length; Tenax generates authoritative id |
| `Idempotency-Key` | Best-effort replay protection for non-streaming; see limitations below |

A system/developer message semantics mismatch between native providers must be explicitly adapted **only** if the meaning can be preserved. Track compatibility in a matrix and fail early otherwise. Do not assume models are interchangeable merely because their API endpoints look similar.

### 5.5 Non-streaming response

Return a valid documented compatible Chat Completions JSON shape with stable gateway request ID. Include optional safe response headers:

- `x-tenax-request-id`
- `x-tenax-route-id` (opaque ID; no upstream secrets)
- `x-tenax-provider` and `x-tenax-model` **only if** project privacy policy allows exposing the chosen upstream.
- `x-tenax-policy-version`

**Do not promise response fields unsupported by the target provider.** Response usage may be provider-reported, estimated, incomplete or absent; internal metering records must distinguish source and confidence.

### 5.6 Streaming SSE

- Emit compatible streaming `data: {JSON chunk}\n\n` events and a terminal `data: [DONE]\n\n` on normal completion.
- Streaming must not buffer the entire response. Support backpressure, cancellation propagation, and provider socket cleanup.
- Preserve ordered content deltas; do not fabricate chunks or tool outputs.
- **Fallback before first externally visible output:** allowed after an upstream failure if deadline/budget permit.
- **Fallback after first streamed chunk:** **forbidden in MVP**; a different model would corrupt the apparent single completion. Close with an explicit documented stream error/truncation outcome; never append a second model's response as if continuous.
- When a client disconnects, cancel upstream work best-effort, close sockets and record possibly incomplete usage. Cancellation does not guarantee the upstream incurred no cost.
- When final provider usage is unavailable (e.g. interrupted streams), flag the cost as `estimated` or `unknown`, not `0`.
- Ensure reverse proxy/load balancer does not buffer SSE or apply inappropriate request-timeout defaults.

### 5.7 Idempotency limitations

Provider inference is not generally exactly-once. With `Idempotency-Key`, Tenax can coalesce/return a **completed non-streaming** response within a project-scoped TTL if stored under an explicit privacy/retention setting. With body retention disabled, default to duplicate-detection metadata but **do not claim replay of identical content**. For streaming, reject concurrent duplicate requests or document that streams cannot be replayed. Client retries after ambiguous network failures can still cause upstream spend.

### 5.8 Error contract

Use consistent JSON for non-streaming failures:

```json
{
  "error": {
    "code": "NO_ELIGIBLE_DEPLOYMENT",
    "message": "No permitted deployment supports the requested capabilities within the active policy.",
    "request_id": "req_demo_123",
    "retryable": false
  }
}
```

Codes include: `UNAUTHORIZED`, `FORBIDDEN`, `INVALID_REQUEST`, `UNSUPPORTED_FEATURE`, `UNKNOWN_MODEL_ALIAS`, `POLICY_NOT_FOUND`, `NO_ELIGIBLE_DEPLOYMENT`, `BUDGET_EXCEEDED`, `RATE_LIMITED`, `UPSTREAM_TIMEOUT`, `UPSTREAM_UNAVAILABLE`, `UPSTREAM_REJECTED`, `STREAM_INTERRUPTED`, `INTERNAL_ERROR`.

Document HTTP status mapping (400 validation, 401 auth, 403 access, 404 unknown aliases where applicable, 409 idempotency conflict, 422 incompatible capabilities, 429 limits/budgets where appropriate, 502 upstream invalid response, 503 unavailable, 504 timeout). Never expose upstream raw errors containing keys, internal URLs, customer prompts, or stack traces. For an already-started SSE response, HTTP status cannot change; document SSE error event conventions and client obligations.

---

## 6. Provider model, capabilities and adapters

### 6.1 Provider/deployment catalog

For each deployment store:

- Provider type and endpoint ID (not arbitrary URL supplied by inference caller).
- Provider model identifier and public model alias(es).
- Region and data-routing classification (only verified attributes).
- Enabled/suspended state; credential reference, never plaintext token.
- Capabilities: chat, streaming, system messages, JSON, tools, vision, maximum context/output limits, parameter support.
- Rate limits / concurrency ceilings, if known; unknown is not unlimited.
- Price catalog version and separate input/output/cache categories where applicable.
- Observed latency distributions, success/error time windows, last successful health sample.
- Optional task-quality estimates with sample size and calibration confidence.
- Fallback eligibility and allowed tenants/projects.

**Unknown capabilities default to not eligible for requests requiring those capabilities**; verified manually by admin or integration tests. Never auto-invent from model naming convention.

### 6.2 Adapter contract

```python
from typing import Protocol, AsyncIterator

class ProviderAdapter(Protocol):
    provider_type: str

    def validate_capabilities(self, request, deployment) -> None: ...
    def prepare_request(self, request, deployment) -> dict: ...
    async def complete(self, prepared, *, timeout_seconds: float): ...
    async def stream(self, prepared, *, timeout_seconds: float) -> AsyncIterator[object]: ...
    def normalize_usage(self, provider_response) -> object: ...
    def classify_error(self, error) -> object: ...
```

Use typed interfaces in actual code (not `dict` and `object` placeholders), fixture-driven contract tests and explicit mapping behavior for each supported field.

### 6.3 Adapter v1 order

1. **Mock provider**: deterministic fixtures for success, delayed tokens, timeout, 429, 5xx, malformed output, disconnect, usage; runs locally with no vendor key.
2. **OpenAI**: native chat completion request, compatible response and streaming mapping; honor current API documentation and model capability distinctions.
3. **Anthropic**: native messages API adapter; correct message/system handling and provider-specific SSE translation. Implement only supported text subset initially.
4. **OpenAI-compatible local endpoint** (MVP, used in the flagship demo): configurable local URL by trusted org admin, with tightly constrained host allowlist and security checks. Test against a local mock server and against one real local server (for example Ollama); verify the subset that server actually supports, and do not imply all OpenAI-compatible servers implement every feature.
5. **Gemini** after MVP: follow current API surface and streaming event semantics, not guessed transformations.

### 6.4 Security of endpoints

**SSRF prevention:** A normal tenant must never be able to make Tenax request an arbitrary IP/URL. Permit only recognized provider hosts or **admin-approved** local/custom origins. Enforce HTTPS in hosted environments, block cloud metadata/private ranges unless a deliberately configured self-hosted local adapter permits specific hosts, verify DNS and redirects, re-check resolved IP, and disallow cross-host redirects. Use egress firewall restrictions where possible. Avoid logging full query strings and auth headers.

---

## 7. AdaptiveRouter — actual intelligent routing design

### 7.1 Routing phases

```text
Authenticated request
  -> authorized project + effective policy version
  -> validate message / feature requirements
  -> select project-approved candidate deployments
  -> hard-capability / compliance / limit filters
  -> exclude unhealthy, open-circuit or saturated deployments
  -> compute cost / latency / quality / reliability estimates
  -> apply routing strategy and deterministic tie-break
  -> check per-attempt deadline and budget reservation
  -> dispatch primary attempt
  -> retry or eligible fallback if safe
  -> normalize response and record actual outcome
  -> update rolling estimates asynchronously
```

### 7.2 Mandatory hard constraints

Filter **before** scoring. The router must not violate hard constraints to obtain a higher score:

- Tenant/project/provider allowlist; active policy; virtual key scopes.
- Required API capability and modality; requested max tokens/context support.
- Approved provider region/data-handling restrictions.
- Hard per-request maximum **estimated** cost (plus separately enforced total budget).
- Remaining token/request budget; tenant/project/model rate limit and concurrency slots.
- Circuit-breaker state and temporary provider suspension.
- Compliance and privacy rules; allowed fallback targets.
- Quality gate, where the policy defines one for the request's task class: the deployment has a current passing evaluation result (§7.8).
- Deadline remaining and configured timeout ceiling.

If the model cannot be shown to satisfy a hard requirement, mark candidate **ineligible** with a reason code and return `NO_ELIGIBLE_DEPLOYMENT` where no candidates remain; do not silently loosen governance constraints.

### 7.3 Routing strategies (MVP)

- `fixed`: explicit deployment/alias chosen by admin; controlled fallback list only.
- `lowest_estimated_cost`: cheapest eligible candidate for expected usage.
- `lowest_predicted_latency`: lowest predicted duration or TTFB (configured metric).
- `weighted`: score normalized cost, latency, reliability, optional quality prior.
- `priority`: admin-defined fallback order.

Do **not** claim contextual learning in the MVP solely because routing metrics are updated. Rolling health/latency estimates are **adaptive telemetry**, but not necessarily machine learning.

### 7.4 Cost estimation

Estimated spend depends on predicted input/output tokens and model-specific published rates:

`estimated_cost = predicted_input_tokens * input_rate + predicted_output_tokens * output_rate + applicable_cache/other_components`

Use **Decimal** monetary arithmetic and explicit currency. Rates must include effective dates, source, whether verified, and input/output/cached/reasoning categories as supported. Tokenizer estimates differ by provider; store `estimate_source` and error bounds. Unknown price should either make a candidate ineligible for strict cost policies or trigger an explicitly configured conservative bound.

**Output-token estimate (MVP rule).** Output length is the least certain input to the cost estimate, so use two separate numbers:

- **For scoring:** a rolling average of observed output tokens for the same project and task class, kept per deployment once that deployment has at least the policy's `min_samples` observations. Below that, fall back to the project and task-class average, then to the policy's `default_output_tokens`. Cap the estimate at the request's `max_tokens` when the client supplies one.
- **For budget reservation:** an upper bound, which is the request's `max_tokens` when supplied, and otherwise the smaller of the policy's `max_output_tokens_bound` and the deployment's maximum output limit.

Record which source produced each number in `estimate_source`. Update the rolling averages asynchronously from completed attempts that have provider-reported usage; exclude interrupted streams whose usage is unknown.

**Local deployments.** A local deployment has no provider price list. Its rate card is entered by an admin (zero, or an estimated infrastructure cost per token), marked `admin_declared`, and shown with that label in Insights and Lab. Do not describe a local deployment as free unless the admin declared a zero rate.

Post-response realized spend should use provider-reported usage when available, combined with versioned rates; label it `calculated_from_reported_usage` rather than 'provider billed cost' unless reconciled to invoice data. Retry/fallback costs count toward **total request** spend, even when a failed attempt produced no response.

### 7.5 Latency/reliability estimation

For each deployment and workload class, maintain rolling metrics:

- End-to-end duration, TTFB (for streaming), error rate, timeout rate.
- Windowed EWMA and quantiles from bounded-cardinality histograms.
- Sample count, confidence flag, last updated timestamp.
- Prior fallback to deployment-level measurements if task class has insufficient samples.

A provider's latency depends on prompt length, output length, region, congestion and model. The MVP may use EWMA + token-count buckets; later apply calibrated predictive models. Do not interpret one ping's response time as inference performance.

### 7.6 Weighted strategy

For each feasible candidate `c`, produce **bounded utilities** `u_cost(c)`, `u_latency(c)`, `u_reliability(c)`, `u_quality(c)` between 0 and 1 and compute:

`score(c) = w_cost*u_cost + w_latency*u_latency + w_reliability*u_reliability + w_quality*u_quality`

Weights are nonnegative and sum to 1 (within a numerical tolerance). Publish normalization type and reference bounds in each policy version. Prefer fixed reference ranges tied to published policy rather than re-normalizing from whatever candidates happen to be present. Missing quality is **not a free 100%**: either disable the weight, use a documented conservative prior, or reject the candidate when the policy requires evidence. Record the treatment.

**Illustrative score input**, *not a performance claim*:

| Candidate | Feasible? | Normalized cost | Latency | Reliability | Quality prior |
|---|---|---:|---:|---:|---:|
| Local small model | Yes | 0.95 | 0.80 | 0.75 | 0.55 |
| Cloud fast model | Yes | 0.70 | 0.90 | 0.95 | 0.78 |
| Premium reasoning model | No (deadline) | — | — | — | — |

**Tie-breaking:** (1) score difference within epsilon → prefer lower expected spend; (2) then lower latency; (3) then stable deployment ID sort. Do not use unseeded randomness in default production routing.

### 7.7 Structured decision explanation

Persist fields, not invented AI-generated reasoning:

```json
{
  "request_id": "req_example_123",
  "policy_version": 4,
  "strategy": "weighted",
  "selected_deployment": "deploy_fast_01",
  "selected_score": 0.84,
  "candidates": [
    {
      "deployment": "deploy_fast_01",
      "eligible": true,
      "estimated_cost_usd": "0.0021",
      "predicted_latency_ms": 920,
      "score": 0.84,
      "contributions": {"cost": 0.27, "latency": 0.35, "reliability": 0.22}
    },
    {
      "deployment": "deploy_local_01",
      "eligible": true,
      "estimated_cost_usd": "0.0004",
      "predicted_latency_ms": 2720,
      "score": 0.78,
      "contributions": {"cost": 0.34, "latency": 0.24, "reliability": 0.20}
    },
    {
      "deployment": "deploy_premium_01",
      "eligible": false,
      "reasons": ["DEADLINE_EXCEEDED"]
    }
  ],
  "selection_reason": "HIGHEST_ELIGIBLE_WEIGHTED_SCORE",
  "margin": {
    "runner_up_deployment": "deploy_local_01",
    "score_margin": 0.06,
    "flip_conditions": [
      {"objective": "latency", "achievable": true, "runner_up_needs": {"predicted_latency_ms": 1740}},
      {"objective": "cost", "achievable": false, "reason": "REQUIRED_UTILITY_ABOVE_BOUND"},
      {"objective": "reliability", "achievable": false, "reason": "REQUIRED_UTILITY_ABOVE_BOUND"}
    ]
  }
}
```

The example is illustrative. Its margin values assume weights of cost 0.35, latency 0.40 and reliability 0.25, with latency reference bounds of 100 to 6660 ms. Trace schema must be versioned and avoid leaking hidden customer details across access boundaries. Explanations reflect **decision-time observations**, not rewritten values from current dashboards.

**Decision margin.** For `weighted` decisions with at least two eligible candidates, record the runner-up, the score difference, and one flip condition per weighted objective: the value the runner-up would need on that objective alone, with everything else unchanged, to match the selected candidate's score. Because the score is a weighted sum of bounded utilities, the required utility gain on objective *i* is `score_margin / w_i`; convert it back to the objective's own unit using the policy's reference bounds. If the resulting utility would exceed 1, or the weight is 0, mark the condition `achievable: false`. The margin is computed from decision-time values and stored with the decision. It is not a confidence or a probability and must not be labeled as one. For non-weighted strategies, record the runner-up and the single compared value (for example estimated cost) instead.

### 7.8 Task classification and quality

**MVP** trusts a validated optional caller task class, with `general` as default. Optional deterministic heuristics for workload classification require tests and an opt-out; do not introduce an extra LLM call by default because it adds cost, privacy exposure and latency.

**Quality is difficult to know at request time.** Route quality claims only when backed by relevant labeled evaluations; per-task quality estimates must carry dataset version, sample count, model/policy version and uncertainty. Do not treat arbitrary user thumbs-up as ground truth without checking bias. No online training loop may bypass hard constraints.

**Quality gate (MVP).** The MVP's quality mechanism is a pass/fail gate, not a score. For a task class, a project admin uploads a labeled example set in Tenax Lab and sets a pass bar, for example a minimum exact-match rate. Lab runs the set against each allowed deployment and stores a result with the evaluation-set version, sample count, pass rate, deployment and capability version, and timestamp. A policy can then require a passing result for that task class. Deployments without a current passing result are ineligible under §7.2, and the router chooses among the rest by cost, latency and reliability as usual. Rules:

- Scoring is deterministic in the MVP: exact match for classification, schema validity and field match for extraction. Rubric-graded and LLM-judged tasks are post-MVP.
- A result is valid only for the evaluation-set version and deployment version it was run on. Changing either makes it stale. The policy setting `missing_evaluation` decides whether a stale or missing result rejects the candidate (the default) or only raises a warning.
- Evaluation runs make billable upstream calls and need explicit admin confirmation and a spend limit (§10.7).
- Example sets contain customer content. They are uploaded on purpose, stored encrypted and separately from request telemetry, and do not change the default of no prompt/response retention for live traffic (§13.3).
- Show the sample count next to every pass rate. The policy defines a minimum sample count below which a result cannot pass.
- The `quality` objective weight stays available for teams that have real quality estimates, but the gate is the recommended starting point because it does not require comparing quality scores across models.

### 7.9 Future learning system (explicitly post-MVP)

1. Collect feedback through customer opt-in and labeled eval sets.
2. Separate offline prediction of latency/cost/quality from online selection.
3. Establish fixed-model and weighted baseline performance.
4. Evaluate candidate model offline; record confidence intervals, calibration and dataset leakage checks.
5. Shadow-run new policies without affecting outputs, counting the cost of any shadow upstream calls.
6. Roll out under explicit canary percentages with deterministic assignment, guardrails and rollback.
7. Consider contextual bandits only with reliable reward definitions and logged selection propensities.

**Never** turn the routing engine into a mysterious LLM deciding where to send each request without reproducible reasons and controls.

### 7.10 Observe mode (decision-only shadow)

Observe mode lets a team adopt Tenax without changing which model serves their traffic. The project's active policy is `fixed` (their current model), and the project also names a **shadow policy**. For each request, Tenax serves the fixed route and separately records what the shadow policy would have selected.

- The shadow evaluation makes **no upstream call** and adds no upstream spend. It is a routing decision only.
- It must not delay the response. Evaluate it off the response path, using the same decision-time snapshot (catalog, health, estimates) captured for the served decision. If the shadow evaluation fails or is shed under load, the served request is unaffected.
- Store the shadow decision with its policy version, would-select deployment, candidate eligibility, and estimated cost and latency (§12.1).
- Insights reports the gap between served and shadow routes as an **estimated difference**, with the methodology shown (§14.1). It is not measured savings, because the shadow route was never executed and its output quality was not observed.
- The shadow policy obeys the same hard constraints as any policy. A shadow decision never changes the served route.
- Shadow tests that actually call a second upstream remain post-MVP (§7.9).

The intended adoption path is: observe with a fixed model, compare in Insights and Lab, then publish the shadow policy as the active policy.

---

## 8. Reliability, failover and streaming invariants

### 8.1 Retry classification

Retryable *before any visible output* when policy/deadline permits:

- Transient provider 429 (respect `Retry-After` and rate caps).
- 502/503/504 or network-connect errors.
- Gateway/provider timeout before response start.
- A configurable small set of explicitly classified transient transport failures.

Nonretryable by default:

- Invalid API key (admin action required), 400 bad request/unsupported parameter.
- Permission or region violations; insufficient project funds.
- Context length or capability mismatch that cannot be resolved without changing request semantics.
- Provider refusal/safety response (do not automatically seek a provider that will violate the policy).
- Errors **after** response deltas have been delivered.

Retries may generate cost; enforce `max_total_attempts`, overall deadline and per-attempt budget reservation.

### 8.2 Fallback rules

- Fallback candidates must satisfy **all original policy constraints** and request capabilities.
- No automatic relaxation of privacy/compliance/model restrictions.
- Cross-provider fallback requires successful adapter semantic mapping.
- Never duplicate visible content on a live stream.
- Do not retry non-idempotent custom API calls in future extensions without explicit operation semantics.
- Distinguish same-provider deployment retry from cross-model/provider fallback.
- Record a chain of attempts and final selected/served route.

### 8.3 Circuit breakers and load control

Track per-deployment failures with configured minimum sample size; state `CLOSED`, `OPEN`, `HALF_OPEN`; cooldown and probe budget. Count relevant transport failures, not user validation errors. Half-open probes bounded. Support max concurrency, queuing limit, provider rate caps; if capacity is exhausted, fail quickly or choose another eligible route. Avoid thundering herds with distributed coordination in Redis.

### 8.4 Example failure scenarios to test

| Failure | Expected behavior |
|---|---|
| Primary provider returns 503 before streaming | Retry or fallback to eligible backup |
| 429 with `Retry-After` > remaining request deadline | Skip retry; consider backup |
| Primary returns 400 invalid request | No blind fallback; stable error |
| Provider stalls before first token | Enforce TTFB timeout; eligible failover |
| Stream stops after several chunks | Record `STREAM_INTERRUPTED`; no model splice |
| Customer disconnects | Propagate cancellation best-effort; record partial usage uncertainty |
| Redis unavailable | Use defined fail-closed quota policy for shared hosted gateway; not unlimited traffic |
| Telemetry store temporarily unavailable | Do not lose correctness/security; bounded buffering and degraded observation alert |
| Provider cost unknown under strict budget | Candidate ineligible unless conservative configured bound |
| Published policy changes mid-request | Finish with captured immutable policy snapshot |

---

## 9. Routing policies and configuration

### 9.1 Policy lifecycle

`DRAFT → VALIDATED → PUBLISHED → RETIRED` with immutable published versions. Rollback means re-activating a previously published immutable version, creating an auditable activation event. Each gateway request captures effective policy ID/version at admission, and retains that version for all retries. A project may also designate one validated or published policy version as its **shadow policy** for observe mode (§7.10). Setting or changing it is an audited event and does not affect served traffic.

### 9.2 Example validated policy

```yaml
schema_version: 1
name: balanced-support
status: draft
project_scope: support-prod
routing:
  strategy: weighted
  allowed_model_aliases:
    - support-fast
    - support-premium
  task_class: general
  objective_weights:
    cost: 0.35
    latency: 0.30
    reliability: 0.25
    quality: 0.10
  normalization:
    type: fixed_bounds
    expected_cost_usd: {min: 0.0001, max: 0.05}
    expected_latency_ms: {min: 100, max: 15000}
    reliability: {min: 0.50, max: 1.00}
    quality: {min: 0.0, max: 1.0}
  missing_quality: conservative_prior
  output_token_estimate:
    source: rolling_average
    min_samples: 50
    default_output_tokens: 300
    max_output_tokens_bound: 1024
constraints:
  require_streaming_compatibility: true
  max_estimated_request_cost_usd: "0.10"
  deadline_ms: 25000
  provider_allowlist: [openai, anthropic]
  allowed_regions: [approved_region_a]
  unknown_price_behavior: reject
  quality_gates:
    - task_class: classify
      evaluation_set: support-classify-examples
      min_pass_rate: "0.95"
      min_samples: 100
      missing_evaluation: reject
reliability:
  max_total_attempts: 2
  retry_transient_statuses: [429, 502, 503, 504]
  fallback_before_first_byte: true
  fallback_after_first_byte: false
  timeout_connect_ms: 3000
  timeout_first_byte_ms: 12000
execution:
  mode: proxy
telemetry:
  prompt_retention: disabled
  response_retention: disabled
```

`approved_region_a` is an **example configured region label**, not a claim that a particular provider supports it. Real policies must reference verified regions/deployments. An admin must not be able to select an unknown or unverified region under a strict-region rule. The evaluation-set name, pass rate, sample counts and output-token numbers are likewise example values, not recommended defaults.

### 9.3 Validation requirements

- JSON Schema / Pydantic validation and published schema version.
- Weights sum to 1 and no negative/nonfinite values.
- Timeout budget consistent (`connect < first_byte <= deadline`).
- At least one eligible provider in policy at validation time, noting real eligibility is reevaluated per request.
- Every allowed alias resolves to project-approved deployments; no cross-tenant references.
- If `quality` weight is nonzero, require explicitly documented missing-quality treatment.
- If a quality gate is defined, its evaluation set exists in the same project, uses a supported deterministic scoring method, and names a whitelisted task class. Warn when no allowed deployment currently passes it.
- Output-token estimate settings are present and consistent (`default_output_tokens <= max_output_tokens_bound`).
- Validity of caps, limits, and rate-card references.
- Policies compile into a cached immutable routing configuration; cache invalidation/versioning is tested.
- Simulate a policy against mock cases **before publishing** (warning, not a bypass of hard rules).
- No arbitrary customer code evaluation; no YAML deserialization into executable classes.

---

## 10. Tenax control-plane user interface

### 10.1 Product navigation

```text
TENAX
  Overview

ROUTING
  Requests
  Routing Policies
  Model Catalog

TENAX CONNECT
  Providers & Credentials
  Deployments
  Virtual API Keys

TENAX INSIGHTS
  Usage & Cost
  Latency & Reliability
  Decision Explorer
  Budgets & Limits

TENAX LAB
  Playground
  Benchmarks
  Policy Comparison

ADMIN
  Projects & Environments
  Team & Access
  Audit Logs
  Settings
  Documentation
```

A sidebar can show shorter labels (`Insights`, `Lab`, `Connect`), but page titles and onboarding use the complete module names at least once.

### 10.2 Design philosophy

Enterprise infrastructure console: information-dense but legible, quick to scan, and truthful about actual live vs synthetic data. The user should understand the state of their connected AI traffic within seconds.

**Visual direction:**

- Dark mode and light mode with accessible contrast; graphite/navy-neutral surfaces and restrained jade/teal accents are suitable initial working colors.
- Example dark background `#111923`, accent `#83C9B7`, supporting text `#B8C6D0`; verify WCAG contrast and do not use teal as sole status indicator.
- Clear typography, consistent 4/8px spacing rhythm, strong table layouts, responsive desktop-first information design.
- Keep navigation compact; meaningful charts and real actionable controls. Help text should explain *technical consequence* of a policy setting.
- Stable skeleton loading, loading timeout, no-data, provider-unavailable and permission-denied states.
- Keyboard navigability, focus indicators, sufficient hit targets, semantic labels, reduced-motion support.

**Avoid:** purple-blue hero gradients, glassmorphism, generic chat-first home screens, irrelevant animated blobs, low-contrast dark UIs, decorative icon boxes, fake graphs/metrics, nonfunctional buttons, excessive motion, unmodified component-template appearance, and buzzword copy.

### 10.3 Overview page

**Hero metrics:** Requests (24h), successful responses, p95 TTFB, p95 total duration, calculated upstream spend, estimated baseline difference (explicitly marked). When no live data, show `No requests yet` and an integration onboarding flow, **not** fake charts.

**Visuals:** traffic and errors over time, provider/model distribution, cost by project/model, latency sparkline, recent failed/fallback calls, budget warnings. Tooltips explain metric definitions and incomplete usage estimates.

**Observe mode panel:** when a shadow policy is set, show the served versus shadow route distribution and the estimated cost and latency difference, labeled as estimated, with a link to the methodology and a control to publish the shadow policy as active (§7.10).

### 10.4 Tenax Connect

**Provider setup flow:** choose provider → enter secret through secure form → validate credentials with safe minimal request or metadata endpoint → create deployment → set model identity/capabilities/region/pricing provenance → enable. Reveal only final four characters of masked secrets, last verified date and rotation status. Never retrieve existing plaintext credentials through the UI.

**Deployments table:** alias, provider, verified capabilities, region, status, health, observed p95, last activity, price source, action menu. Credential rotation must not require restarting the whole gateway.

**Virtual keys:** generate, copy **once**, scope, expiry, RPM/TPM limits, revoke, rotate. Show usage attribution and last used; never re-display raw key.

### 10.5 Routing Policies

Structured form (not YAML-only): allowed providers/model aliases; hard constraints; objective sliders/inputs; strategy dropdown; timeouts; failover; stream compatibility; simulation preview; publish confirmation; immutable version diff; rollback. Policy impacts should have explicit warnings (e.g. strict region reduces candidate pool). Advanced YAML/JSON export is optional.

### 10.6 Tenax Insights: Decision Explorer (flagship)

Left panel: sortable requests with timestamp, project, task class, virtual alias, chosen model, status, latency, cost, fallback count. Filters by key/project/provider/policy/correlation ID, error type and date.

Detail panel:

- Request metadata and scope (no body by default).
- Decision-time policy version and candidate table.
- Eligibility constraints, each candidate's normalized score and contributions.
- Decision margin: the runner-up, the score gap, and what would have flipped the result (§7.7). Do not present it as confidence.
- Shadow decision, when observe mode is on: what the shadow policy would have selected and why (§7.10).
- Full attempt timeline: selected target → upstream status → retry/fallback → final outcome.
- Timing waterfall with connect, TTFB, stream duration and gateway overhead if available.
- Input/output token usage by source and calculated cost, including partial attempts.
- Quality rating only if externally evaluated, with provenance and sample size.
- Copy safe trace ID; export metadata within access and retention policy.

### 10.7 Tenax Lab

**Playground:** request composer for supported text/chat subset, choose task class and policy, simulate sample providers or call allowed live test providers after explicit notice. Show response, route, estimated/actual cost and timings. Label live calls as billable.

**Benchmark:** datasets of labeled non-sensitive example tasks, per-model execution, expected task-specific rubric, result comparison and export. Can begin with deterministic fixture-based tests; real quality claims require actual labels and test execution.

**Quality gate:** upload a labeled example set for a task class, choose the scoring method and pass bar, and run it against the allowed deployments after a billable-call confirmation and a spend limit. Show each deployment's pass rate, sample count and pass/fail, and mark stale results. Results feed policy quality gates (§7.8).

**Policy Comparison:** fixed-model vs cheapest-eligible vs latency-first vs weighted; use same workloads, same policy constraints and same data snapshots. If only metadata is stored, replay **decisions** and estimated outcomes, not pretend to regenerate previous completions. Shadow live calls require explicit admin opt-in, provider budget and privacy approval.

### 10.8 Settings/admin

- Org/project creation and membership RBAC.
- Billing entitlements placeholder (no real checkout in MVP).
- Budget alerts, hard/soft cap distinction and activity history.
- Data retention and private payload collection controls.
- API docs, compatibility matrix, quickstart copy buttons.
- Audit trails for credential changes, key revocation, policy changes, access grants and experiment activation.

---

## 11. Control API contracts

The control-plane web app calls `/api/v1`; the inference client calls `/v1`. Authentication and roles differ.

### 11.1 Management endpoints (MVP)

```http
# Current user, organization, projects
GET    /api/v1/me
GET    /api/v1/organizations
POST   /api/v1/organizations
GET    /api/v1/projects
POST   /api/v1/projects
GET    /api/v1/projects/{project_id}

# Provider credentials and deployment catalog
GET    /api/v1/providers
POST   /api/v1/providers
POST   /api/v1/providers/{provider_id}/test
POST   /api/v1/providers/{provider_id}/rotate-credential
DELETE /api/v1/providers/{provider_id}
GET    /api/v1/deployments
POST   /api/v1/deployments
PATCH  /api/v1/deployments/{deployment_id}
GET    /api/v1/deployments/{deployment_id}/health

# Gateway virtual keys
GET    /api/v1/projects/{project_id}/keys
POST   /api/v1/projects/{project_id}/keys
POST   /api/v1/projects/{project_id}/keys/{key_id}/revoke

# Policy lifecycle
GET    /api/v1/policies
POST   /api/v1/policies
GET    /api/v1/policies/{policy_id}
PATCH  /api/v1/policies/{policy_id}/draft
POST   /api/v1/policies/{policy_id}/validate
POST   /api/v1/policies/{policy_id}/publish
POST   /api/v1/policies/{policy_id}/activate-version
GET    /api/v1/policies/{policy_id}/versions

# Tenax Insights
GET    /api/v1/insights/overview
GET    /api/v1/insights/usage
GET    /api/v1/insights/latency
GET    /api/v1/requests
GET    /api/v1/requests/{request_id}
GET    /api/v1/requests/{request_id}/attempts
GET    /api/v1/requests/{request_id}/decision
GET    /api/v1/budgets
POST   /api/v1/budgets

# Tenax Lab
POST   /api/v1/lab/evaluate-policy
POST   /api/v1/lab/benchmarks
GET    /api/v1/lab/benchmarks
GET    /api/v1/lab/benchmarks/{run_id}
POST   /api/v1/lab/compare-policies

# Administration
GET    /api/v1/audit-events
GET    /api/v1/usage-metering
```

Add only routes backed by working service/database implementation. Avoid blank placeholders that return hard-coded success.

### 11.2 Management API conventions

- Session auth via secure `HttpOnly`, `Secure`, `SameSite` cookies (or audited OIDC integration), CSRF protection for cookie-auth mutations.
- Typed schema, stable error envelope and request correlation ID.
- Offset or cursor pagination and bounded date-range queries.
- Strict authorization on resource IDs and query filters; tenant chosen by authenticated membership, never an arbitrary unverified `organization_id` field.
- UTC timestamps, ISO 8601 dates, explicit currency and cost precision.
- Distinguish `estimated`, `reported`, `calculated`, `reconciled` metric provenance.
- API schema/OpenAPI generated and checked in tests.

---

## 12. Database and state management

### 12.1 PostgreSQL tables

| Table | Minimum fields / responsibility |
|---|---|
| `organizations` | id, name, status, created_at |
| `users` | id, email, password_hash/identity_sub, status |
| `organization_memberships` | org_id, user_id, role, status |
| `projects` | id, org_id, environment, name, default_policy_id, shadow_policy_version_id (nullable) |
| `virtual_api_keys` | id, org_id, project_id, key_hash, key_prefix, scopes, expires_at, revoked_at, limits |
| `provider_accounts` | id, org_id, provider_type, secret_ref, allowed_egress, status |
| `deployments` | id, org_id, provider_account_id, model_id, region, endpoint_ref, status, capability_version |
| `model_aliases` | id, org_id, project_id, alias, status |
| `alias_deployments` | alias_id, deployment_id, priority, approval_status |
| `capability_profiles` | deployment_id, version, JSONB validated capability fields, verified_at/source |
| `rate_cards` | deployment_id, currency, decimal rates, categories, verified/source, valid_from/to |
| `routing_policies` | id, org_id, project_id, name, active_version_id |
| `routing_policy_versions` | id, policy_id, version, immutable_jsonb, hash, published_by, published_at |
| `inference_requests` | id, org_id, project_id, key_id, policy_version_id, alias, task_class, status, timestamps |
| `routing_decisions` | request_id, selected_deployment_id, schema_version, candidate_snapshot_jsonb, margin_jsonb, reason, evaluation_ms |
| `shadow_decisions` | request_id, shadow_policy_version_id, would_select_deployment_id, candidate_snapshot_jsonb, estimated cost and latency, evaluation_ms |
| `output_token_stats` | project_id, task_class, deployment_id (nullable), sample count, rolling average, updated_at |
| `upstream_attempts` | id, request_id, ordinal, deployment_id, response_status, error_type, started/ended, usage_status |
| `usage_observations` | request_id/attempt_id, provider_input/output tokens, cache usage, source, confidence |
| `cost_observations` | attempt_id, rate_card_version, amount_decimal, currency, source, uncertainty |
| `deployment_rollups` | bucket_start, deployment_id, sample count, errors, latency histogram summaries |
| `budget_accounts` | org_id, project_id, period, amount_decimal, currency, limit_mode |
| `budget_reservations` | request_id, project_id, reserved_amount, settled_amount, state, expires_at |
| `rate_limit_config` | key/project/provider limit definition; Redis performs live distributed counters |
| `benchmark_runs` | id, project_id, fixture_version, seed, policy versions, metadata |
| `benchmark_results` | run_id, task_case, outcome metrics, trace links, estimate/real flags |
| `evaluation_sets` | id, org_id, project_id, task_class, version, scoring method, item count; encrypted example items stored separately |
| `quality_gate_results` | evaluation_set_id and version, deployment_id, capability_version, sample count, pass rate, passed, run_id, evaluated_at |
| `quality_feedback` | request_id, evaluator_id/type, metric, label, provenance, consent |
| `audit_events` | org_id, actor_id, event, subject, occurred_at, metadata_redacted |
| `billing_usage_events` | project_id, meter, quantity, event_time, idempotency marker |

Do not force request bodies into `inference_requests`: metadata-first schema must function without content persistence. If opted in, store encrypted payloads **separately** with short TTL, explicit consent, retention and access checks.

### 12.2 Schema invariants

- UUID/ULID IDs, UTC timestamps, indexed tenant/project/correlation identifiers, foreign keys and sensible referential actions.
- Monetary fields `NUMERIC`/Decimal, ISO currency codes; no float accounting.
- Publish immutable policy versions and pricing-rate versions; never rewrite past decision snapshots.
- Partition or roll up high-volume request/attempt data as scale requires; define short raw-trace and longer aggregate retention independently.
- Secret material held in managed secret vault or envelope-encrypted blob; database rows store references and metadata. Prevent ORM models from serializing secret bytes.
- Authorization checked for every tenant-owned record; add Postgres Row-Level Security as defense-in-depth where feasible and verified.
- No SQL queries on each streamed token; aggregate usage on completion/attempt boundaries.

### 12.3 Redis key patterns (illustrative)

```text
policy:{org_id}:{project_id}:{policy_version}     # Cached immutable policy
health:{deployment_id}                            # Short TTL rolling state
circuit:{deployment_id}                           # State / cooldown
rpm:{org_id}:{project_id}:{virtual_key_id}:...     # Distributed quota
concurrency:{deployment_id}                       # Leased semaphore
budget:{org_id}:{project_id}:{period}              # Atomic reservation/remaining view
```

Use bounded TTLs, atomic Redis scripts or transactions for budget/quota admission, carefully scoped prefixes, and tests for concurrent races. PostgreSQL remains the durable ledger; implement reconciliation from Redis reservations to DB. On shared hosted deployments, failure of critical quota state should **fail closed or use a strictly bounded configured fallback**, not allow unlimited calls.

---

## 13. Authentication, tenant security, privacy, and threat model

### 13.1 Permissions

| Role | Permitted operations |
|---|---|
| Owner | Manage org, billing/entitlements, team, all project policies and secrets |
| Admin | Manage approved projects/providers/policies/keys subject to owner constraints |
| Engineer | Read traces, create scoped keys and drafts, run allowed tests, cannot loosen security policy |
| Analyst | View permitted spend/performance/experiments, limited sensitive trace metadata |
| Viewer | Read non-sensitive dashboards only |
| Gateway API key | Invoke only scoped inference operations; **never** management endpoints |

All permissions enforced server-side. UI hiding is not an authorization control. Detailed request metadata may be security-sensitive even without prompt bodies.

### 13.2 BYOK credential protections

- Generate provider credential storage with authenticated encryption (envelope/KMS in production); key identifiers and access policies audited.
- Local dev may use a clearly marked temporary dev encryption key; forbid in production.
- Do not log environment variables, API keys, provider `Authorization` headers, query parameters containing secrets, or request/response bodies.
- Key values shown only once on creation; store Tenax virtual key hashes with strong random entropy; prefix only for identification.
- Support credential verification, rotation without downtime, revoke/disable and incident response.
- Restrict secret retrieval to gateway execution identity; ideally admin APIs cannot decrypt secrets.
- Encrypt in transit, validate TLS certificates, prohibit silent fallback to HTTP in cloud hosting.

### 13.3 Data minimization

**Default:** retain request IDs, model/policy, status, timing, token counts and cost metadata, **not prompts or responses**. Tenant admin must explicitly enable sampled content capture for debugging/evaluation, with clear TTL, encryption, RBAC, redaction and legal/privacy review. Never expose one tenant's content to another tenant. Provider data retention policies are independent; Tenax cannot promise that upstream services do not retain submitted data. Quality-gate example sets (§7.8) are content the tenant uploads on purpose; store them encrypted, separately from telemetry, under the same RBAC and retention controls.

### 13.4 Abuse and operational threats

- Stolen virtual key → project scopes, limits, expiry, revocation, anomaly alert.
- Cross-tenant ID enumeration → authenticated tenant-bound queries, RLS/tested authorization.
- SSRF through custom endpoints → allowlist, network egress policy, safe redirects/DNS checks.
- Unbounded spend → request-cost caps, hard budgets, atomic reservations, concurrency limits.
- Routing policy injection → strict schema, no arbitrary code or SQL/expression execution.
- DDoS/resource exhaustion → body size limits, streaming concurrency limits, quotas, backpressure.
- Secret leakage → secure storage, logging redaction, telemetry controls.
- Malicious provider response → parser limits, bounded buffers, validate schema, safe errors.
- Prompt injection → Tenax does not execute instructions from request bodies or provider responses; bodies are opaque user data.
- Misleading observability → label unknown metrics and unavailable cost/quality explicitly.

### 13.5 Minimum security checks before real pilot

Threat model review, dependency scanning, secret scanning, TLS config, CSRF/CORS rules, auth/session test suite, virtual-key rotation, redaction tests, SSRF harness, load-abuse limits, backup/restore drill, tenant-isolation negative tests. Do not claim SOC 2, GDPR compliance or enterprise certification without independent evidence.

---

## 14. Budgeting, metering and financial accuracy

### 14.1 Distinguish financial concepts

1. **Predicted request cost:** forecast before inference based on estimated token usage.
2. **Observed calculated upstream cost:** provider-reported usage multiplied by versioned rate card.
3. **Uncertain estimate:** usage was incomplete, delayed, provider-specific or unreported.
4. **Reconciled billed cost:** matched against actual provider invoice or authoritative billing export (future feature).
5. **Tenax gateway fee:** distinct product fee (future billing), never silently mixed with upstream spend.

Do not show "Savings: $500" unless a defensible counterfactual baseline and methodology are displayed. `Baseline estimated difference` is not verified cash savings.

### 14.2 Budget enforcement

- Org/project/key daily or monthly soft/hard limits (explicit timezone / reset rule, preferably UTC).
- Before dispatch, reserve an estimated upper bound computed from the output-token upper bound in §7.4; when request completes, settle/release reservation.
- Bound max retries and total predicted cost including retries; never ignore retry cost.
- Atomic admission checks across concurrent requests; reconciliation after crashes and reservation TTL expiry.
- Strict hard budgets require conservative pricing estimates; when uncertain, deny or use an explicitly approved safe upper bound.
- Alerts at percentage thresholds without claiming budget accuracy when provider usage remains unverified.

### 14.3 Cost dashboard

Show spend breakdown by provider, model, task class, project, key (permission-controlled), and day. Provide filters and downloadable CSV; reconcile sums at project/org levels with stable UTC boundaries. Distinguish `estimated`, `calculated`, and `reconciled`. Normalize currency only with versioned exchange rates if multiple currencies exist; MVP may require all rate cards in USD and refuse others.

---

## 15. Tenax Lab: sound experiments and benchmarks

### 15.1 Benchmark types

**Contract suite:** deterministic mocks test provider translations, errors, streaming and usage.  
**Performance suite:** synthetic load tests gateway overhead, TTFB, throughput, circuit breaker and Redis failures.  
**Quality suite (after labels):** real model outputs on task-labeled datasets under fixed rubric, cost and latency measurement.  
**Routing suite:** same captured workloads, provider measurements and constraints across alternative policies.

### 15.2 Baselines and fairness

Implement at least:

- Fixed approved model.
- Cheapest eligible model.
- Fastest predicted model.
- Static priority failover.
- Tenax weighted routing policy.

Use **identical test workload**, request size distribution, model eligibility and provider rate cards. Random seeds and policy/dataset versions are stored; report median, p95 and variability over repeated runs. Avoid evaluating a router using outcome data unavailable when the decision was made. For real provider tests, provider conditions shift over time; randomize/interleave assignment and report uncertainty rather than claiming deterministic supremacy.

### 15.3 Quality methodology

Quality is task-dependent. Examples: exact-match for classification with labeled gold set; schema-validity and field accuracy for extraction; deterministic tests for code; expert-graded rubric for open-ended summarization. Report agreement, number of items, missing/error cases and tool/provider versions. An LLM-as-judge score alone is not proof of production quality; calibrate against human labels if used. The MVP quality gate (§7.8) uses only the deterministic methods above: exact match, schema validity and field accuracy.

### 15.4 Reporting output

A report includes: workload version, seed, test window, policy versions, model/deployment versions, sample size, eligibility rules, cost estimator/rate version, success, p50/p95 durations, TTFB, fallback rate, output quality where measured, caveats and CSV/JSON export. Clearly label **simulated**, **replayed**, **live measured**.

---

## 16. Observability and operations

### 16.1 Gateway metrics (Prometheus names are illustrative)

```text
tenax_requests_total{status,route_policy,task_class}
tenax_gateway_routing_seconds_bucket
tenax_gateway_overhead_seconds_bucket
tenax_upstream_attempts_total{provider,error_class}
tenax_upstream_first_token_seconds_bucket
tenax_upstream_duration_seconds_bucket
tenax_stream_interruptions_total{provider}
tenax_fallbacks_total{reason}
tenax_provider_circuit_state{deployment_id}
tenax_budget_rejections_total{scope}
tenax_rate_limit_rejections_total{scope}
tenax_estimated_upstream_cost_total{currency}
tenax_calculated_upstream_cost_total{currency}
tenax_telemetry_events_dropped_total
```

Avoid uncontrolled label cardinality. Never put prompts, user email addresses, virtual key IDs, full request IDs or arbitrary untrusted tags directly in metric labels.

### 16.2 Tracing

Adopt OpenTelemetry GenAI span conventions where stable and applicable; document any extensions. Recommended parent request span encloses routing and all upstream attempts. Trace-safe attributes: org/project opaque internal IDs where access-controlled, alias, provider, deployment, policy version, error class, timing; prompt/response payload capture disabled by default. Log correlation across gateway, policy snapshot, attempts, async telemetry and management view.

### 16.3 Reliability goals — initial engineering hypotheses, not commercial SLA

- Routing algorithm computation **p95 <= 25 ms** for warm cache and a catalog of <= 20 eligible deployments, excluding auth network, external providers and database writes. Tune through benchmarks; report environment.
- Gateway incremental overhead **p95 <= 75 ms** (pre-upstream processing and proxy overhead under representative local load), excluding upstream model time; define measurement precisely.
- Streaming must emit first upstream delta promptly without whole-response buffering.
- Redis/provider failure tests must preserve hard constraints and prevent accidental unlimited spend.
- No cross-tenant access in automated isolation tests.
- No double-recording of success/usage from duplicated telemetry event IDs.

Do not advertise "99.99% uptime" or sub-25ms global inference until a measured deployment supports it.

### 16.4 Operations endpoints and runbooks

- `/health/live`: process running.
- `/health/ready`: gateway able to accept governed requests under configured degradation policy.
- Internal metrics endpoint, protected by network/auth controls.
- Runbooks: provider outage, secret compromise, key leakage, Redis outage, database outage, budget reconciliation, data retention deletion, queue backlog, tracing gap, rollback of policy version.
- Graceful shutdown: stop admission, drain/cancel SSE with bounded timeout, flush limited events, close HTTP pools.

---

## 17. Deployment and local developer environment

### 17.1 Docker Compose reference

```text
web          Next.js management UI
gateway      FastAPI gateway data plane
control-api  FastAPI management API (may share codebase)
worker       Telemetry rollup/experiments/background tasks
postgres     Durable config, usage and audit records
redis        Distributed rate limits, policy cache and health
mock-llm     Deterministic upstream, including failure/stream fixtures
local-llm    Optional local OpenAI-compatible server (e.g. Ollama) behind a Compose profile; not required for CI
```

Use health checks, persistent DB volume, migration-on-deploy step, sensible resource limits, `.env.example`, and seeded **synthetic demo** organization/project/key only in development. User data/secrets must never be checked in.

### 17.2 Example environment configuration

```dotenv
APP_ENV=development
DATABASE_URL=postgresql+psycopg://user:password@postgres:5432/tenax
REDIS_URL=redis://redis:6379/0
TENAX_GATEWAY_PORT=8080
TENAX_CONTROL_API_PORT=8081
TENAX_WEB_PORT=3000
PUBLIC_GATEWAY_BASE_URL=http://localhost:8080
# Development-only, rotate and use KMS/secret vault for hosted deployments:
DEV_ENCRYPTION_KEY=DO_NOT_USE_IN_PRODUCTION
OTEL_EXPORTER_OTLP_ENDPOINT=
PROMPT_LOGGING_ENABLED=false
STREAM_MAX_SECONDS=120
```

Do not use dev secrets in production. Publish an environment variable reference including purpose, accepted values, default and whether secret.

### 17.3 Hosted deployment

Production requires HTTPS, hardened egress rules, externalized secret management, managed DB/Redis where applicable, backups, secure admin authentication, telemetry sinks, tested disaster recovery, separated demo/staging/production and rolling policy deployments. Self-hosting may be a valuable differentiator but is only supported after dedicated install/security documentation and testing.

### 17.4 CI/CD

On every PR: lint, format, type check, unit tests, adapter fixtures, migration validation, API schema compatibility, secret/dependency scanning and core web UI tests. On release: integration suite, load smoke tests, container vulnerability scan, reproducible artifact, migration backup plan and changelog. Deploy behind feature flags for new provider adapters or advanced routing strategies.

---

## 18. Test matrix — release blocking

### 18.1 Core routing tests

- All candidate constraints are enforced before scoring.
- Unknown/unpriced deployment rejected under strict policy.
- Weighted scores normalized correctly with zero/missing metrics.
- Deterministic stable tie-break.
- Policy immutability through request retries.
- Unknown task class falls back to `general` only as documented; forbidden classes rejected.
- Provider/task capability mismatch rejected before dispatch.
- Policy rollback activates the correct immutable version.
- Quality gate: a deployment without a current passing result is ineligible; a stale result is handled per `missing_evaluation`.
- Decision margin and flip conditions match values recomputed from the stored snapshot; unachievable flips are marked.
- `tenax/<task-class>` resolves to the declared class; an unknown class returns `UNKNOWN_MODEL_ALIAS`; a conflicting header is rejected.
- Output-token estimate follows the fallback chain and records its source; budget reservation uses the upper bound.
- Observe mode: the shadow decision is recorded, makes no upstream call, and never changes or delays the served route.

### 18.2 Gateway/adapter contract tests

- Non-streaming OpenAI chat-compatible response shape.
- OpenAI/Anthropic native text role handling, provider-specific errors and token usage mapping.
- Deterministic mock SSE chunk sequence, no buffering, correct termination.
- Fallback on early 503, 429 and TTFB timeout, respecting retries/deadline.
- No fallback after any content delta was exposed.
- Client disconnect closes upstream best-effort and marks usage uncertain.
- Invalid fields and tool-calling attempts explicitly rejected when unsupported.
- Oversized JSON, malformed provider response, invalid unicode and network truncation handled safely.
- Provider secret never appears in any error, response or trace.

### 18.3 Security/concurrency tests

- Virtual API key cannot invoke management routes.
- Revoked/expired key rejected even if cached.
- Cross-tenant IDs inaccessible across every endpoint and query filter.
- Many simultaneous calls never overspend hard budgets because of reservation race.
- Redis outage invokes bounded/fail-closed protection.
- No SSRF through endpoint configuration or redirects.
- Rate limits and max concurrent streams enforced without leaking sockets.
- Logging/analytics contain no prompt/response bodies by default.

### 18.4 Product workflow E2E

1. Sign up or use local test admin; create an org and project.
2. Create/mock-configure two deployments with distinct costs, latency and reliability.
3. Create a project virtual key and copy it once.
4. Create/validate/publish a weighted policy.
5. Call `POST /v1/chat/completions` with `tenax/auto` and get mock response.
6. Inspect a trace showing selected deployment, every evaluated candidate and policy version.
7. Make the primary mock return 503 and observe permitted fallback and preserved response contract.
8. Make primary stream first chunk then fail; verify **no** fallback splice, explicit partial-stream error.
9. Force a hard project budget and verify request is blocked before upstream call.
10. View Insights requests and costs from real persisted metadata.
11. Run Lab policy comparison using identical deterministic fixtures and export results.
12. Verify cross-tenant projects cannot inspect any of the above.

### 18.5 Performance tests

Document hardware, concurrency, request sizes, mock latency, Redis/Postgres versions, provider mix, metrics, saturation and resource usage. Include separate numbers for **gateway overhead** and **end-to-end upstream model time**. Warm/cold caches, many streaming clients, cancelled clients and sustained traffic must be evaluated.

---

## 19. Milestone plan — build in this order

### Phase 0 — Repository and contracts

**Deliverables:** monorepo/bootstrap, `SPEC.md`, `AGENTS.md`, architecture diagram, Docker Compose, CI, `OpenAPI` baseline, mock provider and integration smoke command.

**Done when:** `docker compose up` starts healthy mock/gateway/control/web/db/redis stack; documented request against mock returns correct JSON. No polished dashboard yet.

### Phase 1 — Gateway hot path

**Deliverables:** project-bound virtual key, request validation, `tenax/auto` and `tenax/<task-class>` aliases, provider contract, mock + first real provider, sync proxy, SSE relay, structured errors, safe timeout/cancellation. The first real upstream may be the local OpenAI-compatible adapter, so the hot path is checked against a real model without paid credentials.

**Done when:** official-style SDK client can use Tenax base URL; mocked streaming and error fixtures pass; at least one real adapter (local or cloud) passes integration checks; cloud adapters are checked when credentials are supplied.

### Phase 2 — AdaptiveRouter v1

**Deliverables:** hard constraints, fixed/priority/cheapest/latency/weighted routing strategies, policy versioning, published cache snapshots, candidate explanations with decision margin, basic cost and latency priors, the output-token estimate rule, the quality-gate constraint (evaluated against seeded results until Lab produces them in Phase 6), and observe-mode shadow decisions.

This phase runs against one seeded organization and project, with a seed-defined deployment catalog, capability profiles and rate cards. Every tenant-owned table already carries organization and project IDs and every query is scoped by them, so Phase 3 adds multitenancy without a schema rewrite. Provider credentials come from development-only environment configuration in this phase.

**Done when:** reproducible fixture suite demonstrates correct candidate filtering and choices; selected explanation and margin match scores; policies are immutable across active requests; the routing part of the §4 demo (three different workloads, different choices and reasons) runs against mock and local deployments. Failover and the Insights view of that demo arrive in Phases 4 and 5. This phase is not safe for more than one tenant and must not be exposed outside development.

### Phase 3 — Tenax Connect and multitenancy

**Deliverables:** organizations/projects/RBAC, credentials encryption, provider accounts, model deployment catalog management (replacing the seeded catalog), capability profile, project model alias mapping, provider health, secure key UI.

**Done when:** two organizations can separately configure credentials and make routed calls with no cross-tenant access. Credentials are never returned as plaintext, and no provider credential is read from environment configuration outside development.

### Phase 4 — Resilience and governed spend

**Deliverables:** second native provider, bounded retries, pre-stream cross-provider fallback, circuit breakers, distributed throttles, concurrency control, budgets/reservations, accurate attempt metering.

**Done when:** 429/503/timeout/partial-stream/cancellation and concurrent budget tests all pass. Never resume a partial stream from another provider.

### Phase 5 — Tenax Insights dashboard

**Deliverables:** request history, cost by project/model, latency/error charts, traces/attempt waterfall, fallback counts, policy explanations with decision margin, the observe-mode served-versus-shadow comparison, real-time-ish data refresh, alerts/empty states.

**Done when:** every displayed KPI traces back to persisted events with accuracy/provenance labels; no fabricated samples on production dashboard.

### Phase 6 — Tenax Lab + measurable differentiation

**Deliverables:** playground, fixture benchmark harness, baseline strategy comparison, seeded data, controlled policy simulations/replay and exports, plus quality-gate evaluation sets and runs. Add live benchmarking only with explicit spend/privacy approval.

**Done when:** benchmark reports are reproducible and distinguish `simulated` from `live`; can demonstrate cost/latency/reliability tradeoffs without unearned claims; a stored evaluation result changes which deployments a quality-gated policy treats as eligible.

### Phase 7 — Hardening and pilot readiness

**Deliverables:** auth hardening, audit logs, documented retention controls, security tests, load tests, backups, runbooks, OpenAPI versioned docs, onboarding guide, production-like staging.

**Done when:** release checklist passes and pilot has an explicitly limited/supportable operational envelope.

### Phase 8 — Adaptive quality optimization (optional next release)

**Deliverables:** labeled evaluation inputs, quality priors with sample sizes, live shadow mode (extra upstream calls), confidence and calibration, controlled canary policies and rollback. Contextual bandits only if evaluation methodology is defensible.

**Done when:** measured comparisons demonstrate an improvement with uncertainty and failure analyses; no degradation of fixed compliance constraints.

---

## 20. MVP acceptance criteria — checklist

- [ ] Product identity says **Tenax**, with `AdaptiveRouter` as its internal routing engine.
- [ ] The gateway processes inference/API requests, not warehouse or business-operation fulfillment.
- [ ] Client successfully sends a supported Chat Completions request through `POST /v1/chat/completions`.
- [ ] `model: "tenax/auto"` chooses from an authorized deployment catalog under a published policy.
- [ ] At least two real upstream provider adapters and a deterministic mock adapter exist.
- [ ] Non-streaming and SSE streaming contracts pass automated tests.
- [ ] Capability/region/security/budget constraints filter candidates before scoring.
- [ ] Router supports fixed, priority, cheapest, latency-first and weighted policies.
- [ ] `tenax/<task-class>` model names route with the declared task class, with no custom header needed.
- [ ] An OpenAI-compatible local endpoint adapter works and appears in the demo with an admin-declared rate card.
- [ ] A policy quality gate makes deployments without a current passing evaluation ineligible.
- [ ] Observe mode records shadow decisions with no extra upstream calls and no effect on served traffic.
- [ ] Each weighted decision stores its runner-up, score margin and flip conditions.
- [ ] Cost estimates use the documented output-token rule, and budget reservations use its upper bound.
- [ ] Every request has an immutable policy-version trace with candidate eligibility and score details.
- [ ] Retry and pre-stream fallback work; **mid-stream fallback never splices results**.
- [ ] Circuit breakers and distributed quotas function under concurrent load.
- [ ] Project hard budgets and retries are accounted for with tested atomic reservations.
- [ ] Upstream credentials and virtual keys are stored securely and never returned plaintext.
- [ ] No prompt/response logging by default; explicit retention controls exist.
- [ ] Cross-tenant negative tests pass for management and trace APIs.
- [ ] Tenax Connect configures real deployment adapters, credentials and keys.
- [ ] Tenax Insights shows real persisted traffic/cost/latency/trace records.
- [ ] Tenax Lab can run reproducible routing comparisons and export results.
- [ ] Model/cost/quality metrics identify source, accuracy and uncertainty.
- [ ] A working developer quickstart uses only a Tenax base URL and virtual key.
- [ ] CI, migration, E2E, security and load smoke tests pass with documented commands.

---

## 21. Migration note: if the prior, incorrect spec was already used

The previous file `Tenax_Business_Product_Spec.md` incorrectly modeled warehouse fulfillment. **Do not implement its warehouse-related requirements.** If repository scaffolding exists:

1. Keep generic infrastructure that still fits (auth, Postgres, Redis, Next.js, FastAPI, tests, telemetry, multi-tenancy).
2. Remove/retire warehouse and fulfillment domain modules, inventory, orders and associated UI only after evaluating whether production data exists; do not destructively delete user data.
3. Replace the decision domain with API request/routing/deployment/policy/attempt entities specified here.
4. Rename UI from operational workflow administration to **AI gateway control plane**.
5. Map any generic existing policy engine concepts to typed inference routing constraints where appropriate.
6. Add the gateway **data plane**, SSE streaming and native provider adapters as the critical missing capability.
7. Update README, architecture diagrams, database migrations, contract tests and seed data to align with the corrected product boundary.
8. Treat this **v2.1 document as the sole source of truth**. Record deviations in architecture decision records.

---

## 22. Branding specification

### 22.1 Naming system

| Product area | Official name | Purpose |
|---|---|---|
| Customer-facing platform | **Tenax** | Intelligent API routing and optimization platform |
| Internal routing core | **AdaptiveRouter** | Candidate selection, policy evaluation, scoring and explanations |
| Observability and analytics | **Tenax Insights** | Spend, latency, requests, decisions and reliability dashboards |
| Benchmarking and experiments | **Tenax Lab** | Routing simulations, fixture tests and policy comparisons |
| Provider integrations | **Tenax Connect** | Upstream credentials, adapters, deployments and virtual API keys |

These are modules **inside one Tenax platform**, not independent businesses or separately deployed paid products in the MVP. Keep machine identifiers (API paths and database keys) generic so a potential rebrand requires minimal code change.

### 22.2 Product messaging

**Preferred:**

> Tenax gives developers one gateway to multiple AI providers. It intelligently routes inference requests based on capabilities, cost, latency, reliability and policy constraints, with observable decisions and safe fallback.

**Primary tagline:** *Intelligence behind every decision.*  
**Technical headline:** *One API. Smarter routing. Measurable control.*  
**Alternative:** *Built to decide. Engineered to deliver.*

Avoid phrases suggesting Tenax autonomously runs a business, replaces enterprise operations, guarantees the best answer, or always reduces spend. Say "best eligible route under configured estimates and policy" rather than an absolute “optimal model.”

### 22.3 Name clearance warning

**TENAX is a working brand, not a verified trademark.** The name is already used by multiple companies, including technology/engineering businesses. Before a public commercial launch, conduct trademark similarity searches in relevant classes and target jurisdictions, domain/social handle checks, company-register review, and legal review. Keep branding configurable and do not claim that `tenax.com` or any other domain is available.

---

## 23. Agent-ready implementation prompt

Copy this section into your coding agent **along with the full specification**. The rest of this document is authoritative over this summary.

```text
You are implementing TENAX v2.1, an intelligent AI inference/API routing gateway and SaaS control plane. Its routing engine is called AdaptiveRouter. The flagship route is an OpenAI Chat Completions-compatible gateway with model alias "tenax/auto". Product modules: Tenax Connect (provider integrations), Tenax Insights (traces/analytics), and Tenax Lab (experiments/benchmarks).

IMPORTANT: The old warehouse-fulfillment Tenax specification is WRONG and obsolete. Do not create inventory, warehouse, shipping, employee allocation or ERP functionality.

FIRST: Inspect the repository, summarize current implementation and compare it to SPEC.md. Create a phased implementation plan. Preserve useful infrastructure and migrate wrong-domain code only with care.

BUILD IN VERTICAL SLICES:
1. Docker Compose/local environment, typed schemas, OpenAPI, Postgres migrations and deterministic mock upstream.
2. Gateway POST /v1/chat/completions supporting a documented text/chat subset, non-streaming and SSE streaming, virtual project API keys, "tenax/auto" and "tenax/<task-class>" aliases.
3. Real OpenAI and Anthropic provider adapters, plus an OpenAI-compatible local adapter, with tested request/response normalization. Reject unsupported features explicitly.
4. AdaptiveRouter candidate constraints (including the quality gate), policy versioning, cost/latency/reliability estimates with the output-token rule, weighted selection, stable explanations with decision margin, and observe-mode shadow decisions. Use one seeded org/project, but keep org/project IDs on every tenant-owned table.
5. Full tenant/project/provider/deployment/capability management and secure credential management through Tenax Connect.
6. Retry, timeout, circuit breaker, rate limits, budgets, pre-stream fallback, no mid-stream splice.
7. Request/attempt/usage traces with no content retention by default; functional Insights UI.
8. Seeded mock benchmarks, routing baselines, policy comparison and quality-gate evaluation runs; functional Lab UI.
9. Security testing, tenant isolation, load validation, docs, runbooks and staging readiness.

KEEP THESE RULES:
- The gateway must work before the dashboard is considered complete.
- Real data in production charts; synthetic data labeled.
- No arbitrary HTTP URLs from inference callers; prevent SSRF.
- No hard-constraint bypass for optimization.
- No fake "AI-driven" quality scoring without evaluation evidence.
- No provider secret leakage or prompt/response storage by default.
- No untested mid-stream fallback or silent unsupported parameter dropping.
- Never claim savings without a documented comparison and accurate accounting.
- Use modular architecture and versioned schema/policy/data contracts.
- Do not auto-deploy to production or run costly provider evaluations without explicit approval.

FOR EVERY PHASE: implement backend functionality, expose real APIs, build the UI workflow, write and run tests, document setup and list risks and limitations. Report exact commands and results. Begin with Phase 0/1, not the entire UI at once.
```

---

## 24. Documentation sources and assumptions

The following are **reference documents**, not endorsements or guarantees of API stability. Check current vendor documentation and pin SDK versions when implementing provider adapters:

- OpenAI Chat Completions API reference: <https://platform.openai.com/docs/api-reference/chat/create>
- OpenAI Responses API (future support evaluation): <https://platform.openai.com/docs/api-reference/responses>
- Anthropic API: <https://docs.anthropic.com/en/api/messages>
- Google Gemini API generation/streaming (post-MVP provider adapter): <https://ai.google.dev/gemini-api/docs/text-generation>
- OpenTelemetry GenAI semantic conventions: <https://opentelemetry.io/docs/specs/semconv/gen-ai/>
- LiteLLM gateway capabilities (competitive baseline): <https://docs.litellm.ai/docs/routing> and <https://docs.litellm.ai/docs/proxy/cost_tracking>

**Important:** Vendor endpoints, supported parameters, streaming formats, model prices, model names and region support change. This specification deliberately avoids hard-coding model IDs or market pricing. A coding agent must confirm the live protocol and capability of every integration before calling it production-ready.

---

## 25. Final product-boundary acceptance test

If someone reads only the resulting code and dashboard, they should answer:

**"Tenax is the smart API gateway my application calls. It intelligently chooses and monitors the best permitted model/provider for each AI request, rather than me wiring every provider manually."**

If they instead answer **"Tenax is software that routes warehouse orders or business tasks"**, the implementation has diverged from this specification and must be corrected before proceeding.

**TENAX — One API. Smarter routing. Measurable control.**
