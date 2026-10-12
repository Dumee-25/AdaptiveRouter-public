"""Operate routing policies from a terminal, until the management API exists (Phase 3).

    python -m app.policy_cli list
    python -m app.policy_cli validate FILE
    python -m app.policy_cli publish FILE [--activate]
    python -m app.policy_cli activate POLICY VERSION
    python -m app.policy_cli rollback POLICY
    python -m app.policy_cli default POLICY
    python -m app.policy_cli shadow POLICY VERSION
    python -m app.policy_cli shadow --clear

Each command acts on one project (``--project``, or the only one there is).
Policies are checked against the gateway's catalog when ``DEPLOYMENTS_FILE`` is
set, and every change is recorded in the audit log under ``--actor``.

Publishing never changes what is served: a version only takes effect when it
is activated, and rolling back is activating an earlier one.
"""

import argparse
import getpass
import json
import sys
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from adaptive_router import ValidationReport, document_hash, parse_and_validate
from pydantic import ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import policies
from app.db import create_db_engine
from app.models import Project, RoutingPolicy, RoutingPolicyVersion
from app.settings import Settings


class CliError(Exception):
    """Something the operator can fix; printed as ``error: ...`` with exit status 1."""


def _default_actor() -> str:
    try:
        return f"cli:{getpass.getuser()}"
    except (KeyError, OSError):  # an arbitrary container uid has no passwd entry
        return "cli"


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", help="project id (default: the only project)")
    common.add_argument("--actor", default=None, help="name recorded in the audit log")

    parser = argparse.ArgumentParser(
        prog="python -m app.policy_cli",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("list", parents=[common], help="policies, versions and pointers")

    validate = commands.add_parser(
        "validate", parents=[common], help="check a policy document, change nothing"
    )
    validate.add_argument("file")

    publish = commands.add_parser(
        "publish", parents=[common], help="add a document as the next immutable version"
    )
    publish.add_argument("file")
    publish.add_argument(
        "--activate", action="store_true", help="also make that version the active one"
    )

    activate = commands.add_parser(
        "activate", parents=[common], help="make a version the one requests use"
    )
    activate.add_argument("policy")
    activate.add_argument("version", type=int)

    rollback = commands.add_parser(
        "rollback", parents=[common], help="re-activate the version before the active one"
    )
    rollback.add_argument("policy")

    default = commands.add_parser(
        "default", parents=[common], help="the policy tenax/auto routes under"
    )
    default.add_argument("policy")

    shadow = commands.add_parser(
        "shadow", parents=[common], help="the version observe mode evaluates without serving"
    )
    shadow.add_argument("policy", nargs="?")
    shadow.add_argument("version", nargs="?", type=int)
    shadow.add_argument("--clear", action="store_true", help="stop shadow evaluation")
    return parser


def _load_document(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except OSError as exc:
        raise CliError(f"cannot read {path}: {exc.strerror}") from exc
    except json.JSONDecodeError as exc:
        raise CliError(f"{path} is not valid JSON: {exc.msg} (line {exc.lineno})") from exc
    if not isinstance(value, dict):
        raise CliError(f"{path} must contain a JSON object")
    return value


def _project(session: Session, selector: str | None) -> Project:
    if selector is not None:
        try:
            project_id = UUID(selector)
        except ValueError as exc:
            raise CliError("--project must be a project id (a UUID)") from exc
        project = session.get(Project, project_id)
        if project is None:
            raise CliError(f"there is no project {project_id}")
        return project
    found = session.scalars(select(Project).order_by(Project.name, Project.id)).all()
    if not found:
        raise CliError("there are no projects yet")
    if len(found) > 1:
        raise CliError("there is more than one project; pass --project <id>")
    return found[0]


def _print_issues(report: ValidationReport) -> None:
    for issue in report.errors:
        print(f"error:   {issue.path}: {issue.code}: {issue.message}")
    for issue in report.warnings:
        print(f"warning: {issue.path}: {issue.code}: {issue.message}")


def _list(session: Session, project: Project) -> int:
    rows = session.scalars(
        select(RoutingPolicy)
        .where(RoutingPolicy.project_id == project.id)
        .order_by(RoutingPolicy.name)
    ).all()
    if not rows:
        print("no policies")
        return 0
    for policy in rows:
        versions = session.scalars(
            select(RoutingPolicyVersion)
            .where(RoutingPolicyVersion.policy_id == policy.id)
            .order_by(RoutingPolicyVersion.version)
        ).all()
        labels: list[str] = []
        for version in versions:
            marks = []
            if version.id == policy.active_version_id:
                marks.append("active")
            if version.id == project.shadow_policy_version_id:
                marks.append("shadow")
            labels.append(f"v{version.version}" + (f" ({', '.join(marks)})" if marks else ""))
        default = "  [default]" if policy.id == project.default_policy_id else ""
        print(f"{policy.name}: {'  '.join(labels)}{default}")
    return 0


def _validate(
    session: Session, project: Project, path: str, facts: policies.CatalogFacts | None
) -> int:
    document = _load_document(path)
    context = policies.build_context(session, project=project, document=document, facts=facts)
    parsed, report = parse_and_validate(document, context)
    _print_issues(report)
    if parsed is None or not report.ok:
        print("policy is not valid")
        return 1
    print(f"policy {parsed.name!r} is valid (hash {document_hash(parsed)[:12]})")
    return 0


def _publish(
    session: Session,
    project: Project,
    path: str,
    activate: bool,
    actor: str,
    facts: policies.CatalogFacts | None,
) -> int:
    document = _load_document(path)
    context = policies.build_context(session, project=project, document=document, facts=facts)
    try:
        result = policies.publish_policy(
            session, project=project, document=document, published_by=actor, context=context
        )
    except policies.PolicyValidationError as exc:
        _print_issues(exc.report)
        raise CliError("policy is not valid; nothing was published") from exc

    for issue in result.warnings:
        print(f"warning: {issue.path}: {issue.code}: {issue.message}")
    if result.created:
        print(f"published {result.name} v{result.version} (hash {result.document_hash[:12]})")
    else:
        print(f"{result.name} v{result.version} already has this exact content; nothing added")
    if activate:
        policies.activate_version(
            session, project=project, policy_name=result.name, version=result.version, actor=actor
        )
        print(f"activated {result.name} v{result.version}")
    return 0


def run(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = settings or Settings()
    except ValidationError as exc:
        names = ", ".join(str(error["loc"][0]).upper() for error in exc.errors() if error["loc"])
        print(f"error: invalid configuration: {names}", file=sys.stderr)
        return 1

    owned = engine is None
    db_engine = engine or create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    actor = args.actor or _default_actor()
    try:
        facts: policies.CatalogFacts | None = None
        if settings.deployments_file is not None:
            facts = policies.read_catalog_facts(policies.load_catalog(settings.deployments_file))
        with Session(db_engine) as session, session.begin():
            project = _project(session, args.project)
            return _dispatch(args, session, project, actor, facts)
    except (CliError, policies.PolicyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if owned:
            db_engine.dispose()


def _dispatch(
    args: argparse.Namespace,
    session: Session,
    project: Project,
    actor: str,
    facts: policies.CatalogFacts | None,
) -> int:
    match args.command:
        case "list":
            return _list(session, project)
        case "validate":
            return _validate(session, project, args.file, facts)
        case "publish":
            return _publish(session, project, args.file, args.activate, actor, facts)
        case "activate":
            version = policies.activate_version(
                session, project=project, policy_name=args.policy, version=args.version, actor=actor
            )
            print(f"activated {args.policy} v{version.version}")
        case "rollback":
            version = policies.rollback(
                session, project=project, policy_name=args.policy, actor=actor
            )
            print(f"rolled {args.policy} back to v{version.version}")
        case "default":
            chosen = policies.set_default_policy(
                session, project=project, policy_name=args.policy, actor=actor
            )
            print(f"tenax/auto now routes under {chosen.name}")
        case "shadow":
            if args.clear:
                if args.policy is not None or args.version is not None:
                    raise CliError("--clear takes no policy or version")
                policies.clear_shadow(session, project=project, actor=actor)
                print("shadow evaluation cleared")
            else:
                if args.policy is None or args.version is None:
                    raise CliError("shadow needs a policy and a version, or --clear")
                target = policies.set_shadow_version(
                    session,
                    project=project,
                    policy_name=args.policy,
                    version=args.version,
                    actor=actor,
                )
                print(f"shadow evaluation now uses {args.policy} v{target.version}")
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
