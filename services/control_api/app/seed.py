"""Development seed: one synthetic organization, project and virtual key.

``python -m app.seed`` (the Compose ``seed`` job) makes the local stack usable
without a management UI, which arrives in Phase 3. It refuses to run unless
``APP_ENV=development``, is idempotent, and never prints the key.

SPEC.md section 17.1: seeded synthetic data exists "only in development".
"""

import sys
import uuid
from dataclasses import dataclass

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.db import create_db_engine
from app.models import Organization, Project, VirtualApiKey
from app.settings import Settings
from app.virtual_keys import hash_key, is_valid_key_format, key_prefix

# Stable IDs, so re-running the seed (and the gateway's tests) can rely on them.
_NAMESPACE = uuid.UUID("7d1b1c0e-5d6f-4f55-9a50-1d2f6f0c0a01")
DEV_ORG_ID = uuid.uuid5(_NAMESPACE, "organization/dev")
DEV_PROJECT_ID = uuid.uuid5(_NAMESPACE, "project/dev")

# SPEC.md section 3.1: summarize, classify, extract, code, general.
DEV_TASK_CLASSES = ["general", "summarize", "classify", "extract", "code"]
DEV_KEY_SCOPES = ["inference"]


@dataclass(frozen=True)
class SeedSummary:
    org_id: uuid.UUID
    project_id: uuid.UUID
    key_prefix: str
    created_key: bool


def seed_dev_data(engine: Engine, api_key: str) -> SeedSummary:
    if not is_valid_key_format(api_key):
        raise ValueError("DEV_SEED_API_KEY is not a valid virtual key (tx_<live|test>_<32+ chars>)")

    with Session(engine) as session, session.begin():
        if session.get(Organization, DEV_ORG_ID) is None:
            session.add(Organization(id=DEV_ORG_ID, name="Tenax Dev Organization", status="active"))
            session.flush()
        if session.get(Project, DEV_PROJECT_ID) is None:
            session.add(
                Project(
                    id=DEV_PROJECT_ID,
                    org_id=DEV_ORG_ID,
                    environment="development",
                    name="dev",
                    task_classes=list(DEV_TASK_CLASSES),
                )
            )
            session.flush()

        digest = hash_key(api_key)
        existing = session.scalar(select(VirtualApiKey).where(VirtualApiKey.key_hash == digest))
        if existing is None:
            session.add(
                VirtualApiKey(
                    org_id=DEV_ORG_ID,
                    project_id=DEV_PROJECT_ID,
                    name="dev seed key",
                    key_prefix=key_prefix(api_key),
                    key_hash=digest,
                    scopes=list(DEV_KEY_SCOPES),
                )
            )
        return SeedSummary(
            org_id=DEV_ORG_ID,
            project_id=DEV_PROJECT_ID,
            key_prefix=key_prefix(api_key),
            created_key=existing is None,
        )


def run(settings: Settings, engine: Engine | None = None) -> int:
    if settings.app_env != "development":
        print("error: refusing to seed: APP_ENV is not 'development'.", file=sys.stderr)
        return 1
    if not settings.dev_seed_api_key:
        print("error: DEV_SEED_API_KEY is not set.", file=sys.stderr)
        return 1

    owned = engine is None
    db_engine = engine or create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    try:
        summary = seed_dev_data(db_engine, settings.dev_seed_api_key)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if owned:
            db_engine.dispose()

    state = "created" if summary.created_key else "already present"
    print(
        f"seeded development data: organization {summary.org_id}, project {summary.project_id}, "
        f"key {summary.key_prefix}... ({state})"
    )
    return 0


def main() -> int:
    return run(Settings())


if __name__ == "__main__":
    raise SystemExit(main())
