"""The gateway's database pool: sized and tested as the settings say (Phase 7)."""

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
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("database_pool_size", 0),
        ("database_max_overflow", -1),
        ("database_pool_recycle_seconds", 10),
    ],
)
def test_out_of_range_values_are_refused(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(**{field: value})  # type: ignore[arg-type]
