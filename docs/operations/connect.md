# Tenax Connect: setting up an organization

How an organization gets from nothing to routed requests, using the console. Everything
here can also be done through the [control API](../api/control-api.md). The design is in
ADRs [0017](../adr/0017-credential-vault.md) to [0021](../adr/0021-web-console-server-side-only.md).

An organization owns **providers** and **deployments** (what can be called, with which
credential) and any number of **projects**. A project owns **aliases** (the names its
applications use), **API keys**, **routing policies** and the routing history. Two
organizations never see each other's providers, credentials, models, keys or policies, even
if they use the same names.

## Signing in

Open `http://127.0.0.1:13000/login`.

- **Development.** The seed creates an owner of the development organization. Its address
  and password are `DEV_ADMIN_EMAIL` and `DEV_ADMIN_PASSWORD` in `.env.example`
  (published placeholders; the seed refuses to run outside development). Anyone can also
  create an account at `/signup`; after signing in they are asked to create their own
  organization, which they then own.
- **Anywhere else.** Sign-up is off by default (`SIGNUP_ENABLED`), and there are no e-mail
  invitations yet. Turn sign-up on while the first accounts are created, then off again;
  an owner or administrator then adds existing accounts to the organization from **Team**.

Ten failed sign-ins in a row lock the account for fifteen minutes (`LOGIN_MAX_FAILURES`,
`LOGIN_LOCK_SECONDS`).

## Setting up routing

The console's **Overview** lists the steps and ticks each from what actually exists. In order:

1. **Project.** *Admin > Projects*. A project is an application or environment boundary.
   `development`, `staging` or `production` is a label; the task classes (`general`,
   `classify`, ...) decide which `tenax/<class>` names the project's clients may use.
2. **Provider account.** *Connect > Providers > Add*. Give it a name, a vendor label
   (`openai`, `ollama`, ...; policies match their `provider_allowlist` against it), the
   address, and the credential if it needs one. The address must be a host the operator
   approved (`UPSTREAM_ALLOWED_HOSTS`); anything else is refused when you save. The
   credential is sealed immediately and never shown again, only its last four characters.
   The console then **verifies** the account through the gateway. Only a verified (`active`)
   account is routed to; a `failed` one shows why in plain words (see
   [credentials](credentials.md)).
3. **Deployment.** *Connect > Deployments > Add*. A deployment is one model on one account.
   Everything you declare here is what the router will rely on, and it says so in every
   explanation:

   | You declare | Why it matters |
   |---|---|
   | Model id | What is sent upstream. Changing it makes a new capability version |
   | What it can do | `chat`, `streaming`, `stream usage`, `system messages`, `developer role`. Anything not ticked is treated as unsupported |
   | Context window, output limit | `CONTEXT_WINDOW_EXCEEDED`, `MAX_TOKENS_EXCEEDS_LIMIT` |
   | Region, and whether it is verified | A strict region rule only accepts a verified region |
   | Price per million tokens, and its source | Without a price a deployment is never chosen for `tenax/auto` (`PRICE_UNKNOWN`) |
   | Expected speed (time to first byte, per output token) | Without it, `LATENCY_UNKNOWN`. A declared estimate, not a measurement |
   | Expected reliability | A prior for the reliability score |
   | Timeouts | Per-deployment overrides; `connect < first byte <= deadline` |

4. **Alias.** *Connect > Model aliases*. Map a name your application will use (for example
   `support-chat`) to one or more deployments in priority order. The first usable one
   (enabled, on a verified account) serves. Fallback across deployments happens between
   the aliases of a policy's pool (`tenax/auto`), not yet within one alias's list.
   An alias can only use deployments of the project's own organization.
5. **Policy.** *Routing > Policies*. Start from a template, **Check** it (the same
   validator the API uses, naming the exact problem), publish, activate, and make it the
   default. A policy's `allowed_model_aliases` must exist in this project. Publishing alone
   changes nothing that is served; activating and defaults do, from the next request.
6. **API key.** *Connect > API keys*. The key is shown once; store it then. Give it an expiry
   if it should not live forever.

Then call the gateway as the Overview shows:

```bash
curl http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer <your API key>" \
  -H "Content-Type: application/json" \
  -d '{"model": "tenax/auto", "messages": [{"role": "user", "content": "Say hello."}]}'
```

## Day-two operations

| To | Do |
|---|---|
| Replace a provider's key | *Providers > the account > Replace the credential*, then **Verify**. Used within 2 s (`CATALOG_CACHE_SECONDS`); nothing restarts |
| Stop using a provider at once | *Providers > the account > Disable*. Its deployments stop being routed to within 2 s (`CATALOG_CACHE_SECONDS`). Enabling asks you to verify again |
| Take one model out | *Deployments > the deployment > Disable* (reversible), or **Delete** it once no alias uses it |
| Destroy a stored credential | Delete the account's deployments, then the account |
| Change what a model is | Edit the deployment. A new model, capability or limit is a **new capability version**: earlier quality results are stale until re-evaluated, which can make a quality gate refuse it (`QUALITY_EVALUATION_STALE`) |
| Change a price | Edit the deployment's price. It applies from today; earlier prices are kept |
| Replace an API key | *API keys > Rotate key*: a new key, and the old one keeps working for the grace period you choose (1 hour, 24 hours or 7 days, or revoke it now) |
| Revoke an API key | *API keys > Revoke*. It stops on the next request. The list shows when each key was last used, so an unused one can be found |
| Roll back a policy | *Policies > the policy > Roll back*, or activate an earlier version |
| Try a policy without serving it | *Policies > the policy > Observe…* on a version; each request then also records what it would have chosen, with estimated cost and no extra upstream call. *Turn observe mode off* stops it ([routing policies](routing-policies.md)) |
| Add a teammate | *Admin > Team*, by the e-mail of an existing account, with a role |
| See who changed what | *Admin > Audit log* (owners and administrators) |

## What each role can do

| Role | In the console |
|---|---|
| Owner | Everything, including the organization itself |
| Admin | Everything except the organization; manages engineers, analysts and viewers |
| Engineer | Sees providers (not their credentials), deployments, keys and policies; creates keys; checks policies. Cannot change providers, publish policies or revoke or rotate keys |
| Analyst | Sees projects, deployments and policies |
| Viewer | Sees the organization, projects and deployments |

The console offers only what the role allows; the API refuses the rest even if a request
is made by hand ([API reference](../api/control-api.md#roles-and-permissions)).

## When a request is refused or goes somewhere unexpected

| You see | Look at |
|---|---|
| `404 UNKNOWN_MODEL_ALIAS` | The alias is not mapped in the **project the key belongs to** (aliases are per project), or the `tenax/<class>` is not on the project's task class list |
| `404 POLICY_NOT_FOUND` | No default policy is set, or `x-tenax-policy` names one with no active version |
| `422 NO_ELIGIBLE_DEPLOYMENT` | The message lists why each candidate was excluded. Common: `DEPLOYMENT_DISABLED` (the deployment is disabled, **or its account is not verified**), `PRICE_UNKNOWN`, `LATENCY_UNKNOWN`, a failed quality gate, `PROVIDER_NOT_ALLOWED` (the account's vendor label is not in the policy's allowlist) |
| `500` "The provider credential could not be used" | The stored credential cannot be opened (for instance after a gateway key was retired). Replace it |
| `503` from **Verify** | The control API could not reach the gateway; the account was left as it was |
| Requests succeed but use an unexpected model | Read the decision: *Insights* arrives in Phase 5; until then the explanation is in `routing_decisions.candidate_snapshot` ([routing policies](routing-policies.md#reading-decisions)) |

## Limits in this phase

- Declared, not measured: prices, speeds, reliability and capabilities are what an
  administrator typed, labelled as such. Nothing is probed to fill them in.
- Two adapters: `openai_compatible` (OpenAI-compatible servers, Ollama, vLLM, llama.cpp)
  and `anthropic` (the native Messages API). Retries, fallback, budgets and rate limits
  are in [resilience and spend](resilience-and-spend.md).
- No usage, spend or traces in the console (Phase 5) and no benchmarks (Phase 6).
- No e-mail invitations, password reset or SSO.
