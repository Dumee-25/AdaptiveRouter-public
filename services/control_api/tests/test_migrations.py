import io
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect

from app import models  # noqa: F401  (registers the tables)
from app.db import Base
from app.schema_state import ALEMBIC_INI, alembic_config

TABLES = {
    "organizations",
    "projects",
    "virtual_api_keys",
    "routing_policies",
    "routing_policy_versions",
    "audit_events",
    "evaluation_sets",
    "quality_gate_results",
    "output_token_stats",
    "routing_decisions",
    "shadow_decisions",
    "users",
    "organization_memberships",
    "sessions",
    "provider_accounts",
    "deployments",
    "capability_profiles",
    "rate_cards",
    "model_aliases",
    "alias_deployments",
    "deployment_health",
    "inference_requests",
    "upstream_attempts",
    "usage_observations",
    "cost_observations",
    "budget_accounts",
    "budget_periods",
    "budget_reservations",
    "evaluation_items",
    "evaluation_runs",
    "evaluation_run_items",
    "benchmark_runs",
    "benchmark_results",
    "auth_throttles",
    "policy_canaries",
    "live_shadow_configs",
    "live_shadow_days",
    "live_shadow_results",
}


def _config(url: str) -> Config:
    config = alembic_config()
    config.set_main_option("sqlalchemy.url", url)
    return config


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'migrated.sqlite').as_posix()}"


@pytest.fixture
def migrated_engine(sqlite_url: str) -> Engine:
    command.upgrade(_config(sqlite_url), "head")
    return create_engine(sqlite_url)


def test_there_is_exactly_one_head() -> None:
    script = ScriptDirectory.from_config(alembic_config())

    assert script.get_heads() == ["0012"]


def test_upgrade_renders_offline_without_a_database() -> None:
    output = io.StringIO()
    config = Config(str(ALEMBIC_INI), output_buffer=output)
    config.set_main_option("sqlalchemy.url", "postgresql+psycopg://user:pw@localhost/tenax")

    command.upgrade(config, "head", sql=True)

    sql = output.getvalue()
    assert "CREATE TABLE alembic_version" in sql
    assert "CREATE TABLE virtual_api_keys" in sql
    assert "JSONB" in sql  # the PostgreSQL variant is used
    assert "'0008'" in sql
    # The gateway's own role and exactly its grants (ADR 0032).
    assert "CREATE ROLE tenax_gateway NOLOGIN" in sql
    assert "GRANT SELECT, UPDATE (last_used_at) ON virtual_api_keys TO tenax_gateway" in sql
    granted = {
        table.strip()
        for line in sql.splitlines()
        if line.startswith("GRANT") and " ON " in line and "SCHEMA" not in line
        for table in line.split(" ON ", 1)[1].split(" TO ", 1)[0].split(",")
    }
    assert {"virtual_api_keys", "policy_canaries"} <= granted
    assert granted.isdisjoint({"users", "sessions", "audit_events", "organization_memberships"})
    assert granted.isdisjoint({"evaluation_items", "auth_throttles", "deployment_health"})


def test_upgrade_creates_the_tables(migrated_engine: Engine) -> None:
    assert set(inspect(migrated_engine).get_table_names()) >= TABLES


def test_models_and_migrations_agree(migrated_engine: Engine) -> None:
    # A column added to a model without a migration (or the reverse) shows up here.
    with migrated_engine.connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)

    assert diff == []


def test_downgrade_removes_only_the_tenancy_tables(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")

    command.downgrade(config, "0001")

    tables = set(inspect(create_engine(sqlite_url)).get_table_names())
    assert tables == {"alembic_version"}
