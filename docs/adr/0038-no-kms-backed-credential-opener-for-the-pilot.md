# ADR 0038: No KMS-backed credential opener for the pilot

- Status: Accepted
- Date: 2026-12-12

## Context

ADR 0017 seals provider credentials to an X25519 public key the control API holds; only
the gateway holds the private key, and opens a credential for the one call that needs it.
ADR 0017 named a KMS-backed opener (the private key held by a cloud key-management
service, which decrypts on request and never releases the key) as a later step, and the
Phase 7 brief asks to settle it or record why it stays out. SPEC.md 17.2 says to "use
KMS/secret vault for hosted deployments".

## Decision

Not built for the pilot. The private key stays a file given to the gateway alone
(`CREDENTIAL_PRIVATE_KEYS` through `SECRETS_DIR`, ADR 0035), never to the control API, the
web app, a log or the database.

Why:

- **There is no hosted deployment to attach it to.** A KMS is a specific provider's
  service (AWS KMS, Google Cloud KMS, Azure Key Vault, HashiCorp Vault Transit), each with
  its own credentials, network path and cost. Building one now means choosing a provider
  for the owner and paying for it, which the brief rules out without approval, and the
  result could not be tested here against the real service.
- **The design already allows it without a schema change.** A sealed credential names the
  key id it was sealed to, and the opener is one interface (`CredentialOpener`, in one
  place: `providers/credentials.py`). A KMS opener would unwrap a per-credential data key
  through the KMS instead of with a local private key; keys can be rotated across without
  downtime as today.
- **What a KMS adds is narrower than it sounds** for this architecture: the gateway must
  still be able to open every credential it serves, so a compromised gateway can still
  use them while it is compromised. A KMS adds an audit trail of each unwrap and lets the
  key be revoked centrally. Those matter for a multi-region hosted product, not for a
  supervised pilot.

## Consequences

- The pilot operating envelope states that the credential private key is a file on the
  gateway host, readable by the gateway's user only, and that its compromise means
  rotating every provider credential (runbook: secret compromise).
- A hosted deployment chooses its KMS and adds the opener behind the existing interface,
  with contract tests against the provider's local emulator where one exists.
