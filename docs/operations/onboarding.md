# Onboarding a pilot organization

From nothing to an application's first routed request. Part one is the operator's (the
person who runs Tenax); part two is the organization's. What a pilot may and may not rely
on is in the [pilot operating envelope](pilot-envelope.md).

## Part one: the operator

### 1. Run Tenax

Start from the staging layout, which is the production shape on one machine: TLS in
front, nothing else published, secrets as files, a least-privilege database role for the
gateway ([ADR 0040](../adr/0040-a-production-like-staging-stack.md)).

```bash
uv run scripts/tasks.py staging init     # generates every secret into deploy/staging/secrets/
uv run scripts/tasks.py staging up
uv run scripts/tasks.py staging check    # TLS, headers, grants, a request end to end
```

On a real host, replace the Caddyfile's `localhost` sites and `local_certs` with your
domain names (Caddy then gets certificates by ACME), and keep everything else. Check the
[environment reference](environment.md#running-outside-development) line by line.

### 2. Decide which providers are reachable

Organizations can only use hosts in `UPSTREAM_ALLOWED_HOSTS`. Add the provider hosts the
pilot organization will use (for example `api.openai.com`), set
`UPSTREAM_REQUIRE_HTTPS=true`, and restart the gateway and the control API. Add nothing to
`LAB_LIVE_ALLOWED_HOSTS` that you are not willing to have Lab spend on, and none in
`LIVE_SHADOW_ALLOWED_HOSTS` that may not see copies of application requests.

### 3. Create the organization's first owner

Sign-up is off outside development. Create the person, then let them create their
organization in the console:

```bash
docker compose -f deploy/staging/compose.yml exec -T control-api \
  python -m app.admin_cli create-user owner@example.com --password-stdin --actor you < password.txt
```

Give them the temporary password privately (not in the same message as the address), and
ask them to change it on **Your account** at once. Delete `password.txt`. After they have
created the organization, they add their own people in the console (people must exist
first: `create-user` for each, since Tenax sends no e-mail; ADR 0036).

### 4. Back up and schedule retention

```bash
uv run scripts/tasks.py backup --staging        # daily, from cron or a scheduler
uv run scripts/tasks.py restore-drill --staging # monthly, and after any change to backups
uv run scripts/tasks.py staging retention       # daily; add --apply once you agree with the dry run
```

Store dumps encrypted and off the host ([backups](backups.md)); retention windows are in
[retention](retention.md).

### 5. Watch it

Scrape the gateway's `/metrics` on its internal port and set the [alerts](runbooks.md#alerts).
Keep [the runbooks](runbooks.md) where the person on call can find them.

## Part two: the organization

Everything here is in the console; the same operations are in the
[control API](../api/control-api.md). Detailed walkthrough: [Connect](connect.md).

1. **Sign in** and change the temporary password (**Your account**).
2. **Create the organization and a project.** A project is one application: it owns keys,
   aliases, policies and budgets.
3. **Add a provider account**: choose one of the hosts the operator allowed, paste the
   provider's API key (sealed at once, never shown again), and let the console **Verify**
   it.
4. **Declare deployments**: each model on that account, with its capabilities, its rate
   card (your contract's prices) and expected latency. These are declarations, labelled as
   such until traffic measures them.
5. **Map aliases**: the names your application uses (or rely on `tenax/auto` and the
   task classes).
6. **Publish a routing policy**, check it, activate it and make it the project's default.
   Start with `priority` (predictable), or `observe` a weighted policy beside it
   ([routing policies](routing-policies.md)).
7. **Set a budget** (**Budgets**): a hard monthly limit caps what a leaked key can spend.
8. **Create an API key**, shown once. Store it in your application's secret store.
9. **Call Tenax** with the OpenAI SDK, changing only the base URL and the key: Python in
   the [README](../../README.md#call-the-gateway), TypeScript in
   [`examples/typescript`](../../examples/typescript). Log the `x-tenax-request-id` header.
10. **Read Insights** for traffic, cost, latency and each request's routing explanation,
    and **Lab** to compare policies before switching. To change a policy that is in use, follow
    [changing a policy with evidence](routing-policies.md#changing-a-policy-with-evidence).

### Before going live

- [ ] Two people hold the owner role, so a lost password does not lock the organization out.
- [ ] Every key has the narrowest scope and an expiry, and limits where traffic is known.
- [ ] The project has a hard budget.
- [ ] The application handles `retryable` errors with its own backoff, and treats a stream
      without `[DONE]` as incomplete.
- [ ] The application's own logs do not record prompts if Tenax's privacy matters to you:
      Tenax does not store them, but your application might.
