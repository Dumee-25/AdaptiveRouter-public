#!/usr/bin/env python3
"""Task runner for Tenax. Standard library only.

    uv run scripts/tasks.py <task> [options]
    uv run scripts/tasks.py --help

There is deliberately no `make` or `pnpm` requirement: this runs wherever
Python, uv, Node/npm and Docker run, including PowerShell on Windows. CI calls
the same tasks, so local and CI checks cannot drift apart.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

import backup
import load
import smoke
import staging

ROOT = Path(__file__).resolve().parent.parent
# Every Python project (own pyproject.toml, uv.lock, virtualenv): name -> directory.
PYTHON_PROJECTS = {
    "gateway": ROOT / "services" / "gateway",
    "control_api": ROOT / "services" / "control_api",
    "mock_llm": ROOT / "services" / "mock_llm",
    "adaptive_router": ROOT / "packages" / "adaptive_router",
    "tenax_security": ROOT / "packages" / "tenax_security",
}
# The services that expose an OpenAPI document live in OPENAPI_BASELINES below.
WEB_DIR = ROOT / "apps" / "web"
TS_EXAMPLE_DIR = ROOT / "examples" / "typescript"
OPENAPI_DIR = ROOT / "packages" / "schemas" / "openapi"
# service directory -> checked-in baseline file name
OPENAPI_BASELINES = {
    "gateway": "gateway.openapi.json",
    "control_api": "control-api.openapi.json",
}

INSTALL_HINTS = {
    "git": "Install Git: https://git-scm.com/",
    "uv": "Install uv: https://docs.astral.sh/uv/",
    "npm": "Install Node.js (which includes npm): https://nodejs.org/",
    "docker": "Install and start Docker Desktop.",
}


def tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise SystemExit(f"error: '{name}' not found on PATH. {INSTALL_HINTS[name]}")
    return path


def service_dir(service: str) -> Path:
    return PYTHON_PROJECTS[service]


def run(command: Sequence[str], cwd: Path = ROOT) -> bool:
    shown = " ".join(Path(command[0]).stem if i == 0 else part for i, part in enumerate(command))
    print(f"$ {shown}    (in {cwd.relative_to(ROOT) or '.'})", flush=True)
    return subprocess.run(command, cwd=cwd, check=False).returncode == 0


def uv_run(service: str, *args: str) -> bool:
    return run([tool("uv"), "run", "--frozen", *args], cwd=service_dir(service))


def npm(*args: str) -> bool:
    return run([tool("npm"), *args], cwd=WEB_DIR)


def scripts_tool(*args: str) -> bool:
    """Run a Python tool over scripts/ using the gateway's locked environment."""
    return run([tool("uv"), "run", "--frozen", "--project", "services/gateway", *args])


def each_python_service(*args: str) -> bool:
    # Run every service even if an earlier one fails, so one run shows everything.
    results = [uv_run(service, *args) for service in PYTHON_PROJECTS]
    return all(results)


def compose(*args: str) -> bool:
    return run([tool("docker"), "compose", *args])


# --- tasks ------------------------------------------------------------------


def task_install(_: argparse.Namespace) -> bool:
    results = [run([tool("uv"), "sync", "--frozen"], cwd=service_dir(s)) for s in PYTHON_PROJECTS]
    results.append(npm("ci"))
    results.append(run([tool("npm"), "ci", "--no-audit", "--no-fund"], cwd=TS_EXAMPLE_DIR))
    return all(results)


def task_lint(_: argparse.Namespace) -> bool:
    return all(
        [
            each_python_service("ruff", "check", "."),
            scripts_tool("ruff", "check", "scripts"),
            npm("run", "lint"),
        ]
    )


def task_format(args: argparse.Namespace) -> bool:
    if args.check:
        return all(
            [
                each_python_service("ruff", "format", "--check", "."),
                scripts_tool("ruff", "format", "--check", "scripts"),
                npm("run", "format:check"),
            ]
        )
    return all(
        [
            each_python_service("ruff", "format", "."),
            scripts_tool("ruff", "format", "scripts"),
            npm("run", "format"),
        ]
    )


def task_typecheck(_: argparse.Namespace) -> bool:
    return all(
        [
            each_python_service("mypy"),
            scripts_tool("mypy", "--strict", "scripts"),
            npm("run", "typecheck"),
            run([tool("npm"), "run", "typecheck"], cwd=TS_EXAMPLE_DIR),
        ]
    )


def task_test(_: argparse.Namespace) -> bool:
    return all([each_python_service("pytest", "-q"), npm("test")])


def task_openapi(args: argparse.Namespace) -> bool:
    if args.check:
        results = [
            uv_run(service, "pytest", "-q", "tests/test_openapi.py")
            for service in OPENAPI_BASELINES
        ]
        return all(results)

    ok = True
    for service, filename in OPENAPI_BASELINES.items():
        command = [tool("uv"), "run", "--frozen", "python", "-m", "app.openapi_export"]
        print(f"$ uv run python -m app.openapi_export    (in services/{service})", flush=True)
        result = subprocess.run(command, cwd=service_dir(service), capture_output=True, check=False)
        if result.returncode != 0:
            sys.stderr.write(result.stderr.decode("utf-8", errors="replace"))
            ok = False
            continue
        target = OPENAPI_DIR / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(result.stdout)  # bytes: no newline translation on Windows
        print(f"  wrote {target.relative_to(ROOT)}")
    # The web app's TypeScript types come from the control API baseline just written.
    return npm("run", "generate:api") and ok


def task_up(_: argparse.Namespace) -> bool:
    ok = compose("up", "-d", "--build", "--wait", "--wait-timeout", "300")
    if ok:
        print("\nTenax is up (all ports are bound to 127.0.0.1):")
        print("  web          http://127.0.0.1:13000   (override with TENAX_WEB_PORT)")
        print("  gateway      http://127.0.0.1:18080   (TENAX_GATEWAY_PORT)")
        print("  control-api  http://127.0.0.1:18081   (TENAX_CONTROL_API_PORT)")
    return ok


def task_down(args: argparse.Namespace) -> bool:
    extra = ["--volumes"] if args.volumes else []
    return compose("down", "--remove-orphans", *extra)


def task_migrate(_: argparse.Namespace) -> bool:
    return compose("up", "-d", "--wait", "postgres") and compose(
        "run", "--rm", "--build", "migrate"
    )


def task_smoke(args: argparse.Namespace) -> bool:
    return smoke.run(bring_down=args.down, local_llm=args.local_llm)


def task_staging(args: argparse.Namespace) -> bool:
    """The production-like stack in deploy/staging (ADR 0040)."""
    action: str = args.action
    if action == "init":
        return staging.init(force=args.force)
    if action == "up":
        return staging.up()
    if action == "check":
        return staging.check()
    if action == "retention":
        return staging.retention(apply=True)
    return staging.down(volumes=args.volumes)


def task_backup(args: argparse.Namespace) -> bool:
    return backup.backup(staging=args.staging) is not None


def task_restore_drill(args: argparse.Namespace) -> bool:
    dump = Path(args.file).resolve() if args.file else None
    return backup.restore_drill(staging=args.staging, dump=dump)


def task_load(args: argparse.Namespace) -> bool:
    return load.run(
        duration=args.duration,
        concurrency=args.concurrency,
        rate=args.rate,
        failures=args.failures,
        out=args.out,
    )


# Pinned like the images in docker-compose.yml.
GITLEAKS_IMAGE = "ghcr.io/gitleaks/gitleaks:v8.28.0"


def _audit_python() -> bool:
    """pip-audit over each project's locked runtime dependencies (what ships in images)."""
    results: list[bool] = []
    with tempfile.TemporaryDirectory() as tmp:
        for service, directory in PYTHON_PROJECTS.items():
            requirements = Path(tmp) / f"{service}.txt"
            exported = subprocess.run(
                [
                    tool("uv"),
                    "export",
                    "--frozen",
                    "--no-dev",
                    "--no-emit-project",
                    "--no-emit-local",
                    "--format",
                    "requirements-txt",
                    "--quiet",
                    "--project",
                    str(directory),
                    "-o",
                    str(requirements),
                ],
                cwd=ROOT,
                capture_output=True,
                check=False,
            )
            if exported.returncode != 0:
                print(exported.stderr.decode(errors="replace"))
                results.append(False)
                continue
            print(f"-- {service}", flush=True)
            results.append(
                scripts_tool(
                    "pip-audit",
                    "--disable-pip",
                    "--no-deps",
                    "--progress-spinner",
                    "off",
                    "-r",
                    str(requirements),
                )
            )
    return all(results)


def _scan_secrets() -> bool:
    """gitleaks over the committed tree (HEAD), with the published placeholders allowed."""
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "head.tar"
        with archive.open("wb") as out:
            subprocess.run(
                [tool("git"), "archive", "--format=tar", "HEAD"], cwd=ROOT, stdout=out, check=True
            )
        tree = Path(tmp) / "tree"
        with tarfile.open(archive) as bundle:
            bundle.extractall(tree, filter="data")
        return run(
            [
                tool("docker"),
                "run",
                "--rm",
                "--network",
                "none",
                "-v",
                f"{tree}:/scan:ro",
                GITLEAKS_IMAGE,
                "dir",
                "/scan",
                "--config",
                "/scan/.gitleaks.toml",
                "--redact",
                "--no-banner",
                "--exit-code",
                "1",
            ]
        )


def task_scan(args: argparse.Namespace) -> bool:
    """Dependency and secret scanning (SPEC.md 13.5, 17.4)."""
    steps: list[tuple[str, Callable[[], bool]]] = [
        ("pip-audit", _audit_python),
        ("npm audit", lambda: npm("audit", "--omit=dev", "--audit-level=high")),
        (
            "npm audit (examples/typescript)",
            lambda: run(
                [tool("npm"), "audit", "--omit=dev", "--audit-level=high"], cwd=TS_EXAMPLE_DIR
            ),
        ),
    ]
    if not args.no_secrets:
        steps.append(("gitleaks", _scan_secrets))
    failed = []
    for name, step in steps:
        print(f"\n==> {name}", flush=True)
        if not step():
            failed.append(name)
    print("\n" + ("no findings" if not failed else f"FINDINGS: {', '.join(failed)}"))
    return not failed


def task_check(args: argparse.Namespace) -> bool:
    """Everything CI runs except the Compose smoke test."""
    steps: list[tuple[str, Callable[[argparse.Namespace], bool]]] = [
        ("lint", task_lint),
        ("format --check", lambda a: task_format(argparse.Namespace(check=True))),
        ("typecheck", task_typecheck),
        ("test", task_test),
        ("openapi --check", lambda a: task_openapi(argparse.Namespace(check=True))),
    ]
    failed: list[str] = []
    for name, step in steps:
        print(f"\n==> {name}", flush=True)
        if not step(args):
            failed.append(name)
    print("\n" + ("all checks passed" if not failed else f"FAILED: {', '.join(failed)}"))
    return not failed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tasks.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="task", required=True, metavar="task")

    def add(
        name: str, func: Callable[[argparse.Namespace], bool], help_text: str
    ) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(func=func)
        return p

    add("install", task_install, "Install locked dependencies for every service and the web app")
    add("up", task_up, "Build and start the Compose stack, wait until healthy")
    down = add("down", task_down, "Stop the Compose stack")
    down.add_argument("--volumes", action="store_true", help="also delete the database volume")
    add("migrate", task_migrate, "Apply Alembic migrations (starts Postgres if needed)")
    smoke_parser = add(
        "smoke", task_smoke, "Bring the stack up, send the documented request, check the result"
    )
    smoke_parser.add_argument("--down", action="store_true", help="tear the stack down afterwards")
    smoke_parser.add_argument(
        "--local-llm",
        action="store_true",
        help="also call a real model on this machine (Ollama via host.docker.internal)",
    )
    staging_parser = add(
        "staging", task_staging, "The production-like local stack: init, up, check, retention, down"
    )
    staging_parser.add_argument("action", choices=["init", "up", "check", "retention", "down"])
    staging_parser.add_argument(
        "--force", action="store_true", help="init: replace existing secrets"
    )
    staging_parser.add_argument(
        "--volumes", action="store_true", help="down: also delete staging's data"
    )
    backup_parser = add("backup", task_backup, "Dump the database to backups/ (pg_dump -Fc)")
    backup_parser.add_argument("--staging", action="store_true", help="the staging stack's")
    drill = add(
        "restore-drill",
        task_restore_drill,
        "Restore a backup into a throwaway database and check it matches the source",
    )
    drill.add_argument("--staging", action="store_true", help="the staging stack's")
    drill.add_argument("--file", help="a dump to restore (default: take a fresh one)")
    load_parser = add("load", task_load, "Load and failure tests against the running stack")
    load_parser.add_argument(
        "--duration", type=float, default=20.0, help="seconds per phase (paced: at least 60)"
    )
    load_parser.add_argument(
        "--concurrency", type=int, default=16, help="client connections when saturating"
    )
    load_parser.add_argument(
        "--rate",
        type=float,
        default=20.0,
        help="requests a second in the paced phase (the pilot envelope's supported rate)",
    )
    load_parser.add_argument(
        "--failures",
        action="store_true",
        help="add the failing-upstream, Redis and database phases",
    )
    load_parser.add_argument("--out", help="write the report as JSON to this file")
    scan = add("scan", task_scan, "Dependency (pip-audit, npm audit) and secret (gitleaks) scans")
    scan.add_argument("--no-secrets", action="store_true", help="skip gitleaks (needs Docker)")
    add("lint", task_lint, "ruff check and ESLint")
    fmt = add("format", task_format, "ruff format and Prettier (write, or --check)")
    fmt.add_argument("--check", action="store_true", help="check only; change nothing")
    add("typecheck", task_typecheck, "mypy (strict) and tsc")
    add("test", task_test, "pytest and Vitest (includes the OpenAPI drift tests)")
    openapi = add("openapi", task_openapi, "Regenerate the OpenAPI baselines, or --check drift")
    openapi.add_argument("--check", action="store_true", help="fail on drift; change nothing")
    add("check", task_check, "lint, format --check, typecheck, test, openapi --check")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return 0 if args.func(args) else 1


if __name__ == "__main__":
    raise SystemExit(main())
