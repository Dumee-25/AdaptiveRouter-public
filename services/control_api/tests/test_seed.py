from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session

from app.models import Organization, Project, VirtualApiKey
from app.schema_state import alembic_config
from app.seed import DEV_ORG_ID, DEV_PROJECT_ID, DEV_TASK_CLASSES, run, seed_dev_data
from app.settings import Settings
from app.virtual_keys import hash_key

DEV_KEY = "tx_test_dev_only_key_for_local_use_0000000000000000000"


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    url = f"sqlite:///{(tmp_path / 'seed.sqlite').as_posix()}"
    config = alembic_config()
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    return create_engine(url)


def _count(engine: Engine, model: type) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def test_seed_creates_the_org_project_and_key(engine: Engine) -> None:
    summary = seed_dev_data(engine, DEV_KEY)

    assert summary.created_key is True
    assert (summary.org_id, summary.project_id) == (DEV_ORG_ID, DEV_PROJECT_ID)
    with Session(engine) as session:
        project = session.get(Project, DEV_PROJECT_ID)
        assert project is not None
        assert project.org_id == DEV_ORG_ID
        assert project.environment == "development"
        assert project.task_classes == DEV_TASK_CLASSES
        key = session.scalar(select(VirtualApiKey))
        assert key is not None
        assert key.key_hash == hash_key(DEV_KEY)
        assert key.project_id == DEV_PROJECT_ID
        assert key.scopes == ["inference"]
        assert key.revoked_at is None
        assert key.expires_at is None


def test_the_plaintext_key_is_never_stored(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY)

    with Session(engine) as session:
        key = session.scalar(select(VirtualApiKey))
        assert key is not None
        stored = " ".join(
            str(value) for value in (key.name, key.key_prefix, key.key_hash, key.scopes)
        )
    assert DEV_KEY not in stored
    assert key.key_prefix == DEV_KEY[:12]


def test_seed_is_idempotent(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY)
    second = seed_dev_data(engine, DEV_KEY)

    assert second.created_key is False
    assert _count(engine, Organization) == 1
    assert _count(engine, Project) == 1
    assert _count(engine, VirtualApiKey) == 1


def test_a_different_key_is_added_not_swapped(engine: Engine) -> None:
    seed_dev_data(engine, DEV_KEY)
    seed_dev_data(engine, "tx_test_another_dev_only_key_0000000000000000000")

    assert _count(engine, VirtualApiKey) == 2
    assert _count(engine, Project) == 1


def test_an_invalid_key_is_refused(engine: Engine) -> None:
    with pytest.raises(ValueError, match="not a valid virtual key"):
        seed_dev_data(engine, "not-a-key")

    assert _count(engine, Organization) == 0


def test_run_refuses_outside_development(engine: Engine) -> None:
    settings = Settings(database_url="sqlite://", app_env="production", dev_seed_api_key=DEV_KEY)

    assert run(settings, engine) == 1
    assert _count(engine, Organization) == 0


def test_run_needs_a_key(engine: Engine) -> None:
    settings = Settings(database_url="sqlite://", app_env="development")

    assert run(settings, engine) == 1


def test_run_seeds_and_does_not_print_the_key(
    engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(database_url="sqlite://", app_env="development", dev_seed_api_key=DEV_KEY)

    assert run(settings, engine) == 0

    out = capsys.readouterr().out
    assert "seeded development data" in out
    assert DEV_KEY not in out
    assert _count(engine, VirtualApiKey) == 1
