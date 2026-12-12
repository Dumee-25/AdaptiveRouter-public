# ADR 0035: Secrets from files

- Status: Accepted
- Date: 2026-12-12

## Context

Every service read its configuration, secrets included, from environment variables. An
environment variable is visible to `docker inspect`, to anyone who can read the process's
environment, and to crash reporters and debug pages that dump it. SPEC.md 17.3 asks for
"externalized secret management" in production. Docker, Compose and Kubernetes all mount
secrets as files.

## Decision

- The gateway's and the control API's settings (`pydantic-settings`) read a field from a
  file named after it in `SECRETS_DIR` when that variable is set: `DATABASE_URL` from
  `$SECRETS_DIR/database_url`, `CREDENTIAL_PRIVATE_KEYS` from
  `$SECRETS_DIR/credential_private_keys`, and so on. An environment variable still wins
  over a file, so development is unchanged.
- The staging stack (ADR 0040) passes every secret this way and none in the environment;
  its check fails if a generated secret appears in any container's configuration.
- Services that are not ours read their own `*_FILE` conventions (PostgreSQL's
  `POSTGRES_PASSWORD_FILE`) or are given a small wrapper that reads the file into a
  config file on a tmpfs (Redis's `requirepass`, so the password is in no process's
  arguments).
- The web server holds no secret at all (ADR 0021), so it needs none of this.

## Consequences

- A secret file is read once at start; rotating one means restarting the service, as an
  environment variable did. Rotation procedures are in the runbooks.
- This is not a secret *manager*: the files come from wherever the platform keeps them
  (Compose secrets here, a Kubernetes Secret or a vault agent elsewhere). A KMS is a
  separate question (ADR 0038).
