# Provider credentials

How Tenax stores the keys organizations bring for their model providers, how to
configure the keys that protect them, and what to do when something goes wrong. The
design and its reasons are in [ADR 0017](../adr/0017-credential-vault.md) and
[ADR 0020](../adr/0020-verification-and-multitenancy-in-the-gateway.md).

## What happens to a credential

```text
administrator --(HTTPS)--> console --> control API --seal--> database  (sealed, 1 row per account)
                                                                |
request --> gateway: read the catalog --open (private key)--> call the provider --> response
```

- **Entering one.** An administrator pastes the key into the console (or
  `POST /api/v1/providers`). The control API seals it to a *public* key and stores the
  result. From then on it can be replaced but not read, by anyone, through any endpoint.
- **What is shown.** The account's name, vendor, address, status, when it was last
  verified and replaced, and the last four characters of the key if it is at least 12
  characters long. Nothing else, in the console, the API, the audit log, an error or a
  log line.
- **Using one.** The gateway reads the sealed value with the rest of the catalog,
  opens it with its *private* key for the one deployment it is about to call, uses
  it, and keeps nothing. A credential is bound to its own organization and account: a
  stored value copied to another account does not open.
- **Replacing one.** `rotate-credential` (a button on the account page) seals the new
  value; the gateway uses it within `CATALOG_CACHE_SECONDS` (2 s by default, ADR 0043).
  Nothing restarts.
- **Verifying one.** `Verify` (the console also does it when it creates an account) asks
  the gateway to open the credential and list the provider's models: one request, no
  tokens, no user content.
  The result is recorded on the account as `active` or `failed`, with a code from the
  table below, plus a health sample on each deployment of the account. Only `active`
  accounts are routed to.

## Development

Nothing to configure. Both services derive a keypair from the placeholder
`DEV_ENCRYPTION_KEY`, which every service **refuses to start with** unless
`APP_ENV=development` (and `APP_ENV` defaults to `production`). The seed job registers
the credential the bundled mock upstream expects (`DEV_MOCK_PROVIDER_KEY`) the same way
an administrator would, by sealing it into the database; it is never in the gateway's
environment.

## Outside development

Three things are required, and the services refuse to start without them:

1. A keypair. Generate one anywhere you trust, from a checkout:

   ```bash
   uv run --project packages/tenax_security python -c "from tenax_security.vault import encode_key, generate_keypair; private, public = generate_keypair(); print('private:', encode_key(private)); print('public: ', encode_key(public))"
   ```

2. The **public** key in the control API's environment, and the **private** key in the
   gateway's, each in a key map under an id of your choosing (lower-case letters, digits,
   `.`, `_`, `-`; up to 32 characters):

   | Service | Variable | Example |
   |---|---|---|
   | control API | `CREDENTIAL_PUBLIC_KEYS` | `{"k1":"<public>"}` |
   | control API | `CREDENTIAL_ACTIVE_KEY_ID` | `k1` (optional while there is only one key) |
   | gateway | `CREDENTIAL_PRIVATE_KEYS` | `{"k1":"<private>"}` |

3. `DEV_ENCRYPTION_KEY` **unset**, and `APP_ENV=production` (or `staging`).

The private key is a secret: put it in your platform's secret store, give it only to
the gateway, and never to the control API, the web app or a log. The public key is not a
secret. Losing the private key makes every stored credential unreadable (they must be
entered again); there is no recovery by design.

## Rotating the keypair

Credentials name the key they were sealed to, so a new key can be introduced without
downtime:

1. Generate `k2`. Add its **private** key to the gateway's `CREDENTIAL_PRIVATE_KEYS`
   (keeping `k1`) and restart the gateway.
2. Add its **public** key to the control API's `CREDENTIAL_PUBLIC_KEYS`, set
   `CREDENTIAL_ACTIVE_KEY_ID=k2`, and restart the control API. New and replaced
   credentials are now sealed to `k2`; existing ones still open with `k1`.
3. To retire `k1`, replace each credential sealed to it (nothing can re-seal them
   without the plaintext, which only the gateway can read), then check none are left:

   ```sql
   SELECT secret_key_id, count(*) FROM provider_accounts
   WHERE secret_sealed IS NOT NULL GROUP BY 1;
   ```

   When no row says `k1`, remove its private key from the gateway.

## If something leaks

| What | Consequence | Do |
|---|---|---|
| A provider key (someone pasted it, or the provider reports misuse) | The provider's key is exposed, not Tenax | **Disable** the account (routing stops within 2 s), revoke the key at the provider, then replace the credential and **Verify**. The audit log (`provider.*`) shows who changed what |
| A database dump | Sealed values only. Useless without a private key | Nothing to rotate for the credentials; treat the rest of the dump (keys' hashes, e-mails, policies, audit entries) as exposed |
| The control API is compromised | The attacker can *replace* credentials and change configuration as an administrator, but cannot read a stored one | End every session (`UPDATE sessions SET revoked_at = now() WHERE revoked_at IS NULL`, or `admin_cli revoke-sessions EMAIL` per person), review the audit log, replace the credentials they could have touched. More in the [runbooks](runbooks.md#a-secret-leaked) |
| The gateway's private key | Anyone who also has the database can open every credential | Generate a new keypair, deploy it as above, and have organizations replace their credentials; retire the leaked key |
| A virtual key (the one applications use) | It can spend that project's quota | Revoke it (effective on the next request) or rotate it with a grace period |

To destroy a stored credential outright, delete the account's deployments and then the
account (the sealed value goes with the row).

## Verification results

The gateway answers with a code from a fixed set; the provider's own reply is never
returned or stored.

| Code | Meaning | Usual fix |
|---|---|---|
| `UPSTREAM_REJECTED_CREDENTIAL` | The provider answered 401 or 403 | Replace the credential |
| `UPSTREAM_UNREACHABLE` | The address could not be reached | Check the address and the network path |
| `UPSTREAM_TIMEOUT` | No answer within the first-byte timeout | Retry; raise the deployment's timeouts if it is slow |
| `UPSTREAM_UNAVAILABLE` | The provider answered 408, 429 or 5xx | Retry later |
| `UPSTREAM_REJECTED` | Another 4xx | Check the address, including any path prefix |
| `UPSTREAM_PROBE_UNSUPPORTED` | The server has no model listing at `/v1/models` | See limitations |
| `ENDPOINT_NOT_ALLOWED` | The address is not in the operator's `UPSTREAM_ALLOWED_HOSTS` (or is not `https` where required) | Ask the operator to approve the host |
| `CREDENTIAL_UNREADABLE` | The stored value cannot be opened by this gateway (its key was retired, or the row was tampered with) | Enter the credential again |
| `ACCOUNT_NOT_FOUND` | The gateway cannot see the account | Retry; if it persists, the two services use different databases |
| `UNSUPPORTED_PROVIDER_TYPE` | No adapter for the account's provider type | Only `openai_compatible` exists |
| `UPSTREAM_ERROR` | The gateway sent a verdict that is not in this set | Check the gateway version |

If the gateway itself cannot be reached, verifying is a `503` and the account is left as
it was: not being able to ask is not a failed credential.

## Limitations

- **No KMS or HSM.** The private key is configuration given to the gateway. A KMS-backed
  opener is another implementation of the same interface (ADR 0017) and belongs to
  Phase 7.
- **No bulk re-seal.** Changing the keypair means replacing credentials; nothing outside
  the gateway can read them to re-seal.
- **Verification proves authentication, not capability.** An account that lists models
  may still fail on a particular model; capabilities, prices and regions stay declared.
- **A provider with no model listing cannot be verified**, and only verified (`active`)
  accounts are routed to. All current targets (OpenAI-compatible servers, Ollama, vLLM,
  llama.cpp, the mock) have one. Anything else needs its own adapter (Phase 4).
- **A credential is at most 1024 bytes** and one per account. Custom headers, mutual TLS
  and cloud-provider signing are not supported.
- **Transport.** Set `UPSTREAM_REQUIRE_HTTPS=true` anywhere real credentials are used, so a
  credential is never sent over plain HTTP; the development stack talks HTTP to
  localhost services.
