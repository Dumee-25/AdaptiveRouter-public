import io

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.schema_state import ALEMBIC_INI, alembic_config


def test_there_is_exactly_one_head() -> None:
    script = ScriptDirectory.from_config(alembic_config())

    assert script.get_heads() == ["0001"]


def test_upgrade_renders_offline_without_a_database() -> None:
    output = io.StringIO()
    config = Config(str(ALEMBIC_INI), output_buffer=output)
    config.set_main_option("sqlalchemy.url", "postgresql+psycopg://user:pw@localhost/tenax")

    command.upgrade(config, "head", sql=True)

    sql = output.getvalue()
    assert "CREATE TABLE alembic_version" in sql
    assert "INSERT INTO alembic_version" in sql
    assert "'0001'" in sql
