"""Phase 7 smoke checks: hardening, against the real stack.

What SPEC.md section 19, Phase 7, and its ADRs claim, checked on the running services:
the gateway connects as its own least-privilege role (ADR 0032); its internal routes and
metrics are on a port that is not published (ADR 0033); every request that was routed has
its decision (ADR 0034); the metrics count real traffic; and the TypeScript example runs
against the gateway unchanged.

``smoke.py`` calls ``hardening_checks`` after the other phases' checks, so the stack has
seen plenty of traffic. Standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

Expect = Callable[[object, object], None]
HttpCall = Callable[..., tuple[int, dict[str, str], Any]]
SqlCall = Callable[..., str]
Register = Callable[[str, Callable[[], None]], None]

ROOT = Path(__file__).resolve().parent.parent
TS_EXAMPLE = ROOT / "examples" / "typescript"
METRICS_PROBE = (
    "import urllib.request;"
    "print(urllib.request.urlopen('http://127.0.0.1:9090/metrics', timeout=5).read().decode())"
)


@dataclass(frozen=True)
class Context:
    gateway: str
    dev_key: str
    expect: Expect
    http: HttpCall
    sql: SqlCall
    # Runs `docker compose <args>` and returns (exit code, stdout).
    compose: Callable[..., tuple[int, str]]
    # A service's environment as Compose resolves it.
    environment: Callable[[str], dict[str, str]]


def hardening_checks(ctx: Context, register: Register) -> None:
    expect, http, sql = ctx.expect, ctx.http, ctx.sql

    def gateway_role() -> None:
        url = ctx.environment("gateway")["DATABASE_URL"]
        expect(urlsplit(url).username == "tenax_gateway", "the gateway is not tenax_gateway")
        connected = sql("SELECT count(*) FROM pg_stat_activity WHERE usename = 'tenax_gateway'")
        expect(int(connected) > 0, "no connection from tenax_gateway")
        privileges = sql(
            "SELECT has_table_privilege('tenax_gateway', 'deployments', 'SELECT'),"
            " has_table_privilege('tenax_gateway', 'inference_requests', 'INSERT'),"
            " has_table_privilege('tenax_gateway', 'users', 'SELECT'),"
            " has_table_privilege('tenax_gateway', 'sessions', 'SELECT'),"
            " has_table_privilege('tenax_gateway', 'audit_events', 'SELECT'),"
            " has_table_privilege('tenax_gateway', 'routing_policy_versions', 'UPDATE'),"
            " has_column_privilege('tenax_gateway', 'virtual_api_keys', 'key_hash', 'UPDATE'),"
            " has_column_privilege('tenax_gateway', 'virtual_api_keys', 'last_used_at', 'UPDATE'),"
            " (SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls"
            "  FROM pg_roles WHERE rolname = 'tenax_gateway')"
        )
        expect(privileges == "t|t|f|f|f|f|f|t|f", f"tenax_gateway privileges: {privileges}")

    def internal_routes_hidden() -> None:
        for method, path in (
            ("GET", "/metrics"),
            ("POST", "/internal/v1/probe"),
            ("POST", "/internal/v1/lab/completions"),
        ):
            status, _, _ = http(method, f"{ctx.gateway}{path}", {} if method == "POST" else None)
            expect(status == 404, f"{method} {path} on the public port returned {status}")
        # `compose port` prints ":0" and exits 0 for an unpublished port on some Compose
        # versions, so read what the container actually publishes.
        code, listed = ctx.compose("ps", "--format", "json", "gateway")
        expect(code == 0 and listed.strip(), "could not list the gateway container")
        try:
            parsed = json.loads(listed)
            rows = parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            rows = [json.loads(line) for line in listed.splitlines() if line.strip()]
        published = {
            publisher.get("TargetPort")
            for row in rows
            for publisher in row.get("Publishers") or []
            if publisher.get("PublishedPort")
        }
        expect(8080 in published, f"the gateway's public port is not published: {published}")
        expect(9090 not in published, "the gateway's internal port 9090 is published")

    def metrics_count_traffic() -> None:
        code, text = ctx.compose("exec", "-T", "gateway", "python", "-c", METRICS_PROBE)
        expect(code == 0, "could not read /metrics on the internal port")
        for needle in (
            'tenax_requests_total{status="ok"',
            "tenax_gateway_overhead_seconds_bucket",
            "tenax_gateway_routing_seconds_bucket",
            "tenax_requests_refused_total",
        ):
            expect(needle in text, f"/metrics has no {needle}")
        for line in text.splitlines():
            if line.startswith('tenax_requests_total{status="ok"'):
                expect(float(line.rsplit(" ", 1)[1]) > 0, line)
        expect(ctx.dev_key not in text and "tx_test_" not in text, "a key in /metrics")

    def every_routed_request_has_its_decision() -> None:
        # Applications' requests. Lab's own calls (origin 'lab') carry the decision of
        # the Lab run that made them, stored with the run (ADR 0030), not here.
        counts = sql(
            "SELECT count(*), count(*) FILTER (WHERE d.request_id IS NULL)"
            " FROM inference_requests r"
            " LEFT JOIN routing_decisions d ON d.request_id = r.request_id"
            " WHERE r.origin = 'api'"
        )
        total, missing = (int(value) for value in counts.split("|"))
        expect(total > 0, "no requests recorded")
        expect(missing == 0, f"{missing} of {total} requests have no decision")

    def typescript_example() -> None:
        node = shutil.which("node")
        expect(node is not None, "node is needed to run the TypeScript example")
        expect(
            (TS_EXAMPLE / "node_modules" / "openai").is_dir(),
            "examples/typescript is not installed: run `tasks.py install`",
        )
        env = {**os.environ, "TENAX_BASE_URL": f"{ctx.gateway}/v1", "TENAX_API_KEY": ctx.dev_key}
        result = subprocess.run(
            [str(node), "index.ts"],
            cwd=TS_EXAMPLE,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        output = result.stdout + result.stderr
        expect(result.returncode == 0, "\n" + output.strip())
        expect("request id: req_" in output, output)
        expect("streamed: " in output and "refused: 404 UNKNOWN_MODEL_ALIAS" in output, output)
        for line in result.stdout.splitlines():
            print(f"        {line}")

    register("the gateway connects as tenax_gateway, with only the grants it needs", gateway_role)
    register("internal routes and /metrics are not on the public port", internal_routes_hidden)
    register("the private listener's metrics count real traffic", metrics_count_traffic)
    register("every routed request has its decision", every_routed_request_has_its_decision)
    register("the TypeScript example runs against the gateway", typescript_example)
