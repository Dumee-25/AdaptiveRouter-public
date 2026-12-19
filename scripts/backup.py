"""Back up the database, and prove a backup restores (docs/operations/backups.md).

    uv run scripts/tasks.py backup [--staging]
    uv run scripts/tasks.py restore-drill [--staging] [--file backups/....dump]

``backup`` writes a PostgreSQL custom-format dump (``pg_dump -Fc``, one consistent
snapshot) and its SHA-256 to ``backups/`` (git-ignored). ``restore-drill`` restores a dump
(a fresh one unless ``--file`` is given) into a throwaway PostgreSQL container of the same
image, with nothing published, and checks it: the restore finishes without an error, the
schema is at the source's Alembic revision, every table is there with the same number of
rows as the source, the immutability trigger and the gateway role's grants came back. Then
it removes the container and reports how long the restore took. Standard library only.

A dump holds everything in the database: password hashes, session hashes and the sealed
provider credentials (sealed, so useless without the gateway's private key, which is not
in the database). Keep backups encrypted and access-controlled like the database itself.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUPS = ROOT / "backups"
STAGING_COMPOSE = ROOT / "deploy" / "staging" / "compose.yml"
POSTGRES_IMAGE = "postgres:18.6-trixie"
# Created in a fresh cluster before restoring: roles are cluster-wide and not in a dump.
ROLES = ("tenax_gateway",)
TABLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
# Inside the throwaway container only.
RESTORE_PATH = "/tmp/restore.dump"  # noqa: S108


class DrillFailed(Exception):
    pass


def _docker() -> str:
    path = shutil.which("docker")
    if path is None:
        raise SystemExit("error: 'docker' not found on PATH. Install and start Docker Desktop.")
    return path


def _compose_args(staging: bool) -> list[str]:
    return ["compose", "-f", str(STAGING_COMPOSE)] if staging else ["compose"]


def _psql(container_args: list[str], query: str) -> str:
    result = subprocess.run(
        [_docker(), *container_args, "psql", "-U", "tenax", "-d", "tenax", "-tAX", "-c", query],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise DrillFailed(f"query failed: {result.stderr.strip()[-500:]}")
    return result.stdout.strip()


def _source(staging: bool) -> list[str]:
    return [*_compose_args(staging), "exec", "-T", "postgres"]


def backup(*, staging: bool) -> Path | None:
    BACKUPS.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = BACKUPS / f"tenax-{'staging' if staging else 'dev'}-{stamp}.dump"
    started = time.monotonic()
    with target.open("wb") as out:
        result = subprocess.run(
            [_docker(), *_source(staging), "pg_dump", "-U", "tenax", "-d", "tenax", "-Fc"],
            cwd=ROOT,
            stdout=out,
            stderr=subprocess.PIPE,
            check=False,
        )
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        print(f"backup failed: {result.stderr.decode(errors='replace').strip()[-500:]}")
        return None
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".dump.sha256").write_text(f"{digest}  {target.name}\n", encoding="utf-8")
    size = target.stat().st_size
    print(
        f"wrote {target.relative_to(ROOT)} ({size / 1024:.0f} KiB, "
        f"{time.monotonic() - started:.1f} s), sha256 {digest[:16]}..."
    )
    return target


def _table_counts(container_args: list[str]) -> dict[str, int]:
    tables = _psql(
        container_args,
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename",
    ).split()
    if any(not TABLE_NAME.fullmatch(name) for name in tables):
        raise DrillFailed("an unexpected table name")
    # Names checked just above; identifiers cannot be bound as parameters.
    union = " UNION ALL ".join(
        f"SELECT '{name}', count(*) FROM public.\"{name}\""  # noqa: S608
        for name in tables
    )
    rows = _psql(container_args, union) if union else ""
    counts: dict[str, int] = {}
    for line in rows.splitlines():
        name, count = line.split("|")
        counts[name] = int(count)
    return counts


def _verify_digest(dump: Path) -> None:
    digest_file = dump.with_suffix(".dump.sha256")
    if not digest_file.exists():
        raise DrillFailed(f"{digest_file.name} is missing: the dump cannot be checked")
    expected = digest_file.read_text(encoding="utf-8").split()[0]
    if hashlib.sha256(dump.read_bytes()).hexdigest() != expected:
        raise DrillFailed("the dump does not match its SHA-256")


def restore_drill(*, staging: bool, dump: Path | None) -> bool:
    try:
        source_counts = _table_counts(_source(staging))
        source_revision = _psql(_source(staging), "SELECT version_num FROM alembic_version")
        if dump is None:
            dump = backup(staging=staging)
            if dump is None:
                return False
        _verify_digest(dump)
        report = _drill(dump, source_counts, source_revision)
    except DrillFailed as failure:
        print(f"restore drill FAILED: {failure}")
        return False
    print(json.dumps(report, indent=2))
    print("restore drill passed")
    return True


def _drill(dump: Path, source_counts: dict[str, int], source_revision: str) -> dict[str, object]:
    name = f"tenax-restore-drill-{secrets.token_hex(4)}"
    docker = _docker()
    subprocess.run(
        [
            docker,
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_USER=tenax",
            "-e",
            "POSTGRES_DB=tenax",
            "-e",
            f"POSTGRES_PASSWORD={secrets.token_urlsafe(24)}",
            POSTGRES_IMAGE,
        ],
        capture_output=True,
        check=True,
    )
    scratch = ["exec", name]
    try:
        _wait_ready(scratch)
        for role in ROLES:
            _psql(scratch, f"CREATE ROLE {role} NOLOGIN")
        subprocess.run([docker, "cp", str(dump), f"{name}:{RESTORE_PATH}"], check=True)
        started = time.monotonic()
        restored = subprocess.run(
            [
                docker,
                *scratch,
                "pg_restore",
                "-U",
                "tenax",
                "-d",
                "tenax",
                "--exit-on-error",
                RESTORE_PATH,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        restore_seconds = time.monotonic() - started
        if restored.returncode != 0:
            raise DrillFailed(f"pg_restore: {restored.stderr.strip()[-800:]}")

        revision = _psql(scratch, "SELECT version_num FROM alembic_version")
        if revision != source_revision:
            raise DrillFailed(f"schema at {revision}, source at {source_revision}")
        counts = _table_counts(scratch)
        missing = sorted(set(source_counts) - set(counts))
        if missing:
            raise DrillFailed(f"tables missing after restore: {missing}")
        differing = {
            table: (source_counts[table], counts[table])
            for table in source_counts
            if counts[table] != source_counts[table]
        }
        if differing:
            # The source is compared live; on a busy stack run the drill when it is quiet.
            raise DrillFailed(f"row counts differ (source, restored): {differing}")
        trigger = _psql(
            scratch,
            "SELECT count(*) FROM pg_trigger WHERE tgname = 'routing_policy_versions_immutable'",
        )
        if trigger != "1":
            raise DrillFailed("the policy-version immutability trigger was not restored")
        grant = _psql(
            scratch,
            "SELECT has_table_privilege('tenax_gateway', 'deployments', 'SELECT') "
            "AND NOT has_table_privilege('tenax_gateway', 'users', 'SELECT')",
        )
        if grant != "t":
            raise DrillFailed("the gateway role's grants were not restored as they were")
        return {
            "dump": str(dump.relative_to(ROOT)),
            "dump_bytes": dump.stat().st_size,
            "restore_seconds": round(restore_seconds, 2),
            "alembic_revision": revision,
            "tables": len(counts),
            "rows": sum(counts.values()),
        }
    finally:
        subprocess.run([docker, "rm", "-f", name], capture_output=True, check=False)


def _wait_ready(scratch: list[str], seconds: float = 60) -> None:
    """The image's entrypoint starts the server twice (init, then for real); wait for both."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        probe = subprocess.run(
            [
                _docker(),
                *scratch,
                "psql",
                "-U",
                "tenax",
                "-d",
                "tenax",
                "-tAc",
                "SELECT current_setting('listen_addresses')",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip() == "*":
            return
        time.sleep(1)
    raise DrillFailed("the scratch database did not start")
