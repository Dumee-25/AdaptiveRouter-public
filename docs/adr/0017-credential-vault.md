# ADR 0017: Provider credentials are sealed to a public key and opened only by the gateway

- Status: Accepted
- Date: 2026-10-17

## Context

Phase 3 lets organizations bring their own provider keys (SPEC.md section 13.2).
The spec asks for authenticated encryption, rotation without downtime, only the
last four characters ever shown, a clearly marked development key that is
forbidden elsewhere, and, "ideally", that admin APIs cannot decrypt secrets. Phase
3's done-when adds: credentials are never returned as plaintext, and no provider
credential is read from environment configuration outside development.

The usual design, one symmetric key that encrypts on write and decrypts on read,
lets the service that handles administrators' requests read every tenant's
credentials back. That is the thing to avoid.

## Decision

**Split the two directions across two kinds of key.** The control API holds only
*public* keys, so it can seal a credential when an administrator enters or
replaces it and has no way to open one. The gateway holds the *private* keys and
opens a credential only at the moment it calls the provider. A compromise of the
service that takes administrators' requests does not reveal a stored credential.

**The envelope** (`packages/tenax_security/.../vault.py`) is ECIES: an ephemeral
X25519 key agrees a secret with the gateway's public key, HKDF-SHA256 turns it into
an AES-256-GCM key, and the credential is encrypted with the header and a context
as authenticated data.

```text
TXV1 | len(key id) | key id | ephemeral public key (32) | nonce (12) | ciphertext + tag
```

**The context binds a credential to its owner.** It is
`<org_id>:<provider_account_id>`, defined once and used by both services. A sealed
blob copied onto another account, in the same organization or another, fails to
open. The Compose smoke test does exactly this against PostgreSQL.

**Key ids make rotation possible without downtime.** New credentials are sealed to
the active key; every blob names the key it was sealed to, so older blobs still
open as long as that private key is configured. The control API takes
`CREDENTIAL_PUBLIC_KEYS` (JSON of id to base64url key) and
`CREDENTIAL_ACTIVE_KEY_ID`; the gateway takes `CREDENTIAL_PRIVATE_KEYS`. Both
refuse to start without keys, so a missing setting fails at startup rather than on
the first request.

**Development.** `DEV_ENCRYPTION_KEY` derives a keypair for both services from one
placeholder. Setting it in any `APP_ENV` other than `development` is a startup
error, and `APP_ENV` defaults to `production`, so nothing development-only runs by
accident. The same flag guards the seed.

**No provider credential comes from the environment.** The Phase 1 catalog's
`api_key_env` is gone, and the gateway has no setting that names a provider
credential. The only secrets in the gateway's environment are infrastructure ones
(the credential private keys, the database URL, the internal token).

**What is shown.** The account stores the sealed blob, the key id and the date it
was last replaced. A "last four characters" hint is stored only when the secret is
at least 12 characters, because the last four of a shorter one is too large a
share of it. Nothing else is returned: not by the API, the console, an audit event,
an error or a log line. The smoke test searches every response and page it makes
for the credentials it set.

**Opening is one function.** `providers/credentials.open_credential` is the only
place a credential is opened. The result lives in the `Deployment` value built for
that one call and is never cached. A failure to open is reported as a uniform
"could not be used": a rotated-out key, a copied row and tampering are
indistinguishable to anyone but an operator reading the log, which names the
account id and nothing else.

## Consequences

- A credential cannot be shown or recovered. A lost one is replaced
  (`rotate-credential`), which seals the new value and takes effect on the next
  request with no restart.
- The control API cannot test a credential, because it cannot open one. Verifying
  an account is therefore the gateway's job (ADR 0020).
- Changing the keypair means credentials sealed to the old public key keep
  working until they are replaced, but nothing can re-seal them without the
  plaintext, which only the gateway can read. A bulk re-seal would have to run
  inside the gateway's trust boundary; it is not built.
- SPEC.md 13.2 says "envelope/KMS in production". Phase 3 uses asymmetric sealing
  with private keys supplied to the gateway as configuration (a secret store or
  orchestrator secret, not a file in the image). A KMS-backed opener is another
  implementation of `CredentialOpener`; it belongs with hosted deployment hardening
  (Phase 7).
- A credential may be at most 1024 bytes.
- An account cannot be moved to another organization: the context would no longer
  match. Re-creating it is the intended path.
