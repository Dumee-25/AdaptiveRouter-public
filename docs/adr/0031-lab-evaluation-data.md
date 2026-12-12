# ADR 0031: Lab data: what is stored, for how long, who reads it, how it is labelled

- Status: Accepted
- Date: 2026-12-12

## Context

Tenax keeps no prompt or response by default (SPEC.md section 13). Lab is the one module that
must handle content on purpose: an evaluation set is labelled examples a tenant uploads so a
deployment can be scored (7.8), a live benchmark sends workload prompts, and the playground
shows an answer. Section 13 asks that example sets be stored encrypted, separately from
telemetry, under the same RBAC and retention controls. The Phase 6 brief adds: retain only
what scoring needs, and keep it out of the request ledger.

## Decision

### What is stored, and where

| Data | Stored? | Where, in what form |
|---|---|---|
| Evaluation item (input and expected answer) | Yes, until replaced or purged | `evaluation_items.sealed`: sealed to the Lab worker's public key (`tenax_security.lab_data`, magic `TXD1`, its own key set and derivation label, so a provider-credential key cannot open it nor the reverse). Each item is bound to its organization, set, version and position: copied to another row it fails to open. Beside it only `input_chars` |
| A set's instructions (its system message) | Yes, with the items | Sealed the same way, as ordinal 0 of the version |
| A set's metadata | Yes | `evaluation_sets`: name, task class, scoring method, version, item count, pass bar, minimum samples, `synthetic`, and a SHA-256 `content_digest` of the canonical content, so a person can confirm two uploads were identical |
| A deployment's answer to an item | **No** | The worker scores it in memory and drops it |
| A scored item | Yes | `evaluation_run_items`: pass, fail or error, an error code, duration, cost and the trace id. No text |
| A quality result | Yes | `quality_gate_results`: set and version, deployment and capability version, sample count, pass rate, passed, error count, `source = 'lab'`, run id |
| A workload | In the repository | Synthetic fixture files, versioned, with a digest. A run stores the cases' features (task class, lengths, roles, token limits), never the messages |
| A replay's inputs | Features only | The recorded requests' features and outcomes, read from the ledger and decisions, which never held content |
| A live call's prompt and answer | **No** | Sent through the gateway, scored (when the workload has an expected answer) and dropped |
| The playground's prompt and answer | **No** | Sent through the gateway and returned once in the Server Action's result; not in a URL, cookie, storage, cache or log |
| The call itself | Yes, as any request | The ledger row (`inference_requests` with `origin = 'lab'`), its attempts, cost and routing decision: identifiers, timings, tokens and cost, no content |

So the request ledger holds Lab's calls (spend must be governed and visible) but never Lab's
content; the sealed items are in their own table, and nothing else holds content.

### Who can read it

- **Nobody, through the product.** No route returns an item, instruction or answer. The
  control API and the seed job hold only the public keys (`LAB_DATA_PUBLIC_KEYS`,
  `LAB_DATA_ACTIVE_KEY_ID`); the private keys (`LAB_DATA_PRIVATE_KEYS`) are given to the
  `lab-worker` alone, which opens an item for the one call that scores it. In development
  both are derived from `DEV_ENCRYPTION_KEY`, as provider credentials are, and refused outside
  `APP_ENV=development`.
- Metadata, results and runs: `lab.read` (owner, admin, engineer, analyst), within the
  organization only. Creating, versioning and purging sets and starting evaluation runs:
  `evaluations.manage` (owner, admin).
- Every one of those changes writes an audit event (`lab.evaluation_set_created`,
  `lab.evaluation_set_versioned`, `lab.evaluation_items_purged`,
  `lab.evaluation_run_requested`, `lab.quality_result_recorded`, `lab.playground_called`,
  `lab.benchmark_requested`) with identifiers and versions, never content.

### How long

- Items and instructions are kept for the current version only. Uploading a new version
  deletes the previous version's items in the same transaction. An administrator can delete
  the current items at any time (`DELETE /api/v1/evaluation-sets/{id}/items`); the set then
  cannot be run until a new version is uploaded.
- Results, scored items and runs are kept: they hold no content and are the evidence gates act
  on and audits refer to. A result is valid only for the set version and deployment capability
  version it was measured on (7.8); a gate ignores the rest.
- There is no automatic expiry in Phase 6 (see gaps).

### How it is labelled

- A set says whether its examples are `synthetic` (written for testing) or real. The seeded
  `support-intents` set is synthetic and says so in its file and in the console.
- A quality result says where it came from: `lab` (measured by an evaluation run, labelled
  "live measured") or `seed` (the development fixtures, labelled synthetic).
- Workloads are all synthetic and are tagged so wherever they are listed.

## Consequences

- An evaluation result is evidence a reviewer can trace: which set version, which deployment
  version, how many items, how many errors, which run and which calls in the ledger.
- Losing the Lab data private key makes the sets unrunnable, not readable; results stay valid.
  Rotation adds a key id to the public and private maps; old items keep opening under theirs.
- The content digest is unsalted: someone with `lab.read` who already holds a full candidate
  set could confirm it is the uploaded one. It reveals nothing else; it is not shown to anyone
  outside the organization.
- An upstream provider may keep what it is sent (section 13): live calls go only to hosts the
  operator puts on `LAB_LIVE_ALLOWED_HOSTS` (ADR 0030), which by default is the mock alone.

## Gaps for the owner

- **No retention period.** Section 13 asks for a TTL when content capture is enabled; sets are
  uploaded on purpose and are deleted by replacing or purging them. An optional per-project
  maximum age for evaluation items, enforced by the worker, would close this; it is left for
  Phase 7 with the other retention and data-export work.
- **No redaction on upload.** Items are stored as sent (sealed). The console says they are
  sealed and never shown again; scanning them for personal data before upload is not built.
