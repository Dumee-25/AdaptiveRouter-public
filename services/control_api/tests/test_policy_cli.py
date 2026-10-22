import copy
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session

from app import policy_cli
from app.models import (
    AuditEvent,
    Organization,
    Project,
    RoutingPolicy,
    RoutingPolicyVersion,
)
from app.schema_state import alembic_config
from app.seed import SEED_DATA
from app.settings import Settings

# The escalation policy has no quality gates, so it needs no evaluation set to exist.
BASE: dict[str, Any] = json.loads(
    (SEED_DATA / "policies" / "escalation.json").read_text(encoding="utf-8")
)


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    url = f"sqlite:///{(tmp_path / 'cli.sqlite').as_posix()}"
    config = alembic_config()
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    return create_engine(url)


@pytest.fixture
def project_id(engine: Engine) -> uuid.UUID:
    with Session(engine) as session, session.begin():
        org = Organization(name="org", status="active")
        session.add(org)
        session.flush()
        project = Project(
            org_id=org.id, environment="development", name="dev", task_classes=["general"]
        )
        session.add(project)
        session.flush()
        return project.id


def write(tmp_path: Path, name: str, document: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


def cli(engine: Engine, *argv: str, deployments_file: Path | None = None) -> int:
    settings = Settings(database_url="sqlite://", deployments_file=deployments_file)
    return policy_cli.run(list(argv), settings=settings, engine=engine)


def count(engine: Engine, model: type) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def second_version(tmp_path: Path) -> str:
    changed = copy.deepcopy(BASE)
    changed["constraints"]["deadline_ms"] = 20000
    return write(tmp_path, "escalation-v2.json", changed)


# --- publish, list ------------------------------------------------------------------------


def test_publish_with_activate_then_list(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, "escalation.json", BASE)

    assert cli(engine, "publish", path, "--activate", "--actor", "alice") == 0
    out = capsys.readouterr().out
    assert "published escalation v1" in out
    assert "activated escalation v1" in out

    assert cli(engine, "list") == 0
    assert "escalation: v1 (active)" in capsys.readouterr().out
    with Session(engine) as session:
        assert {e.actor for e in session.scalars(select(AuditEvent))} == {"alice"}


def test_publishing_without_activate_does_not_change_what_is_served(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "publish", write(tmp_path, "a.json", BASE)) == 0
    capsys.readouterr()

    assert cli(engine, "list") == 0
    assert "escalation: v1" in capsys.readouterr().out
    with Session(engine) as session:
        policy = session.scalars(select(RoutingPolicy)).one()
        assert policy.active_version_id is None


def test_publishing_the_same_content_again_adds_nothing(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, "a.json", BASE)
    assert cli(engine, "publish", path) == 0

    assert cli(engine, "publish", path) == 0

    assert "nothing added" in capsys.readouterr().out
    assert count(engine, RoutingPolicyVersion) == 1


# --- validate ---------------------------------------------------------------------------


def test_validate_reports_problems_and_writes_nothing(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = copy.deepcopy(BASE)
    bad["routing"]["objective_weights"]["cost"] = 0.9

    assert cli(engine, "validate", write(tmp_path, "bad.json", bad)) == 1

    out = capsys.readouterr().out
    assert "WEIGHTS_DO_NOT_SUM_TO_ONE" in out
    assert "policy is not valid" in out
    assert count(engine, RoutingPolicy) == 0


def test_validate_accepts_a_good_policy_and_writes_nothing(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "validate", write(tmp_path, "ok.json", BASE)) == 0

    assert "is valid" in capsys.readouterr().out
    assert count(engine, RoutingPolicy) == 0
    assert count(engine, AuditEvent) == 0


def test_publishing_an_invalid_policy_changes_nothing(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = copy.deepcopy(BASE)
    bad["routing"]["objective_weights"]["cost"] = 0.9

    assert cli(engine, "publish", write(tmp_path, "bad.json", bad), "--activate") == 1

    captured = capsys.readouterr()
    assert "WEIGHTS_DO_NOT_SUM_TO_ONE" in captured.out
    assert "nothing was published" in captured.err
    assert count(engine, RoutingPolicy) == 0


def test_a_file_that_is_not_json_is_an_error_not_a_traceback(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    assert cli(engine, "validate", str(broken)) == 1
    assert "is not valid JSON" in capsys.readouterr().err

    assert cli(engine, "validate", str(tmp_path / "missing.json")) == 1
    assert "cannot read" in capsys.readouterr().err


# --- activate, rollback, default, shadow ---------------------------------------------------------


def test_activate_and_roll_back(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "publish", write(tmp_path, "a.json", BASE), "--activate") == 0
    assert cli(engine, "publish", second_version(tmp_path), "--activate") == 0
    capsys.readouterr()

    assert cli(engine, "list") == 0
    assert "v1  v2 (active)" in capsys.readouterr().out

    assert cli(engine, "rollback", "escalation") == 0
    assert "rolled escalation back to v1" in capsys.readouterr().out
    assert cli(engine, "list") == 0
    assert "v1 (active)  v2" in capsys.readouterr().out

    assert cli(engine, "rollback", "escalation") == 1
    assert "no version before 1" in capsys.readouterr().err


def test_the_default_policy_needs_an_active_version(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "publish", write(tmp_path, "a.json", BASE)) == 0
    capsys.readouterr()

    assert cli(engine, "default", "escalation") == 1
    assert "no active version" in capsys.readouterr().err

    assert cli(engine, "activate", "escalation", "1") == 0
    assert cli(engine, "default", "escalation") == 0
    capsys.readouterr()
    assert cli(engine, "list") == 0
    assert "[default]" in capsys.readouterr().out


def test_shadow_can_be_set_and_cleared(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "publish", write(tmp_path, "a.json", BASE), "--activate") == 0
    assert cli(engine, "publish", second_version(tmp_path)) == 0
    capsys.readouterr()

    assert cli(engine, "shadow", "escalation", "2") == 0
    assert cli(engine, "list") == 0
    out = capsys.readouterr().out
    assert "v2 (shadow)" in out
    assert "v1 (active)" in out  # serving is untouched

    assert cli(engine, "shadow", "--clear") == 0
    assert cli(engine, "list") == 0
    assert "shadow" not in capsys.readouterr().out.splitlines()[-1]


def test_shadow_arguments_are_checked(
    engine: Engine, project_id: uuid.UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "shadow") == 1
    assert "needs a policy and a version" in capsys.readouterr().err

    assert cli(engine, "shadow", "--clear", "escalation") == 1
    assert "takes no policy" in capsys.readouterr().err


def test_a_malformed_command_line_is_a_usage_error(engine: Engine, project_id: uuid.UUID) -> None:
    with pytest.raises(SystemExit) as info:
        cli(engine, "activate", "escalation")  # the version is missing

    assert info.value.code == 2


# --- which project -----------------------------------------------------------------------------


def test_with_several_projects_one_must_be_chosen(
    engine: Engine, project_id: uuid.UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    with Session(engine) as session, session.begin():
        org = session.scalars(select(Organization)).one()
        session.add(
            Project(org_id=org.id, environment="development", name="other", task_classes=["g"])
        )

    assert cli(engine, "list") == 1
    assert "more than one project" in capsys.readouterr().err

    assert cli(engine, "list", "--project", str(project_id)) == 0


def test_project_selector_problems_are_reported(
    engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(engine, "list") == 1
    assert "no projects yet" in capsys.readouterr().err

    assert cli(engine, "list", "--project", "not-a-uuid") == 1
    assert "must be a project id" in capsys.readouterr().err

    assert cli(engine, "list", "--project", str(uuid.uuid4())) == 1
    assert "there is no project" in capsys.readouterr().err


# --- catalog and configuration ---------------------------------------------------------------


def test_policies_are_checked_against_the_catalog_when_one_is_configured(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog = tmp_path / "deployments.json"
    catalog.write_text(
        json.dumps({"deployments": [{"alias": "mock-fast", "provider": "mock", "region": "x"}]}),
        encoding="utf-8",
    )

    status = cli(engine, "publish", write(tmp_path, "a.json", BASE), deployments_file=catalog)

    assert status == 1
    assert "UNKNOWN_ALIAS" in capsys.readouterr().out
    assert count(engine, RoutingPolicy) == 0


def test_a_configured_catalog_that_cannot_be_read_is_an_error(
    engine: Engine, project_id: uuid.UUID, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = cli(
        engine,
        "validate",
        write(tmp_path, "a.json", BASE),
        deployments_file=tmp_path / "nope.json",
    )

    assert status == 1
    assert "cannot read the deployment catalog" in capsys.readouterr().err


def test_a_missing_database_url_is_reported_plainly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert policy_cli.run(["list"]) == 1
    assert "DATABASE_URL" in capsys.readouterr().err
