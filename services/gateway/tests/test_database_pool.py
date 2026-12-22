"""The gateway's database settings: the pool and the catalog cache (Phase 7, ADR 0042-0043)."""

import pytest
from pydantic import ValidationError

from app.main import database_engine
from app.settings import Settings

pytestmark = pytest.mark.anyio

URL = "postgresql+psycopg://user:placeholder@127.0.0.1:5432/tenax"


def test_the_defaults_cover_one_process_without_churn() -> None:
    settings = Settings()
    assert settings.database_pool_size == 20
    assert settings.database_max_overflow == 10
    assert settings.database_pre_ping is False
    assert settings.database_pool_recycle_seconds == 1800


def test_a_catalog_is_kept_two_seconds_by_default() -> None:
    assert Settings().catalog_cache_seconds == 2.0
    assert Settings(catalog_cache_seconds=0).catalog_cache_seconds == 0


async def test_the_engine_is_built_from_the_settings() -> None:
    settings = Settings(
        database_pool_size=7,
        database_max_overflow=3,
        database_pre_ping=True,
        database_pool_recycle_seconds=600,
    )
    engine = database_engine(URL, settings)
    try:
        pool = engine.pool
        assert pool.size() == 7  # type: ignore[attr-defined]
        assert pool._max_overflow == 3  # type: ignore[attr-defined]
        assert pool._pre_ping is True
        assert pool._recycle == 600
        # The last connection given back is lent first (ADR 0045).
        assert pool._pool.use_lifo is True  # type: ignore[attr-defined]
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("database_pool_size", 0),
        ("database_max_overflow", -1),
        ("database_pool_recycle_seconds", 10),
        ("catalog_cache_seconds", -1),
        ("catalog_cache_seconds", 11),
    ],
)
def test_out_of_range_values_are_refused(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(**{field: value})  # type: ignore[arg-type]
