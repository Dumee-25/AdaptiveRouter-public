"""End-to-end smoke test of the Compose stack.

Brings the stack up, waits for every health check, sends the documented chat
request (docs/api/chat-completions.request.json) to the gateway and checks the
response. Standard library only; run it through ``tasks.py smoke``.

Checks use ``expect`` rather than ``assert`` so they still run under
``python -O``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
REQUEST_FILE = ROOT / "docs" / "api" / "chat-completions.request.json"

# Long-running services (each has a health check) and the container port each
# one publishes to the host.
PUBLISHED_PORTS = {
    "web": 3000,
    "gateway": 8080,
    "control-api": 8081,
    "mock-llm": 8090,
    "postgres": 5432,
    "redis": 6379,
}
ONE_SHOT = "migrate"
UP_TIMEOUT_SECONDS = 300


class CheckFailed(Exception):
    pass


def expect(condition: object, detail: object) -> None:
    if not condition:
        raise CheckFailed(str(detail))


def _docker() -> str:
    path = shutil.which("docker")
    if path is None:
        raise SystemExit("error: 'docker' not found on PATH. Install and start Docker Desktop.")
    return path


def compose(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_docker(), "compose", *args],
        cwd=ROOT,
        text=True,
        capture_output=capture,
        check=False,
    )


def row_for(rows: dict[str, dict[str, Any]], service: str) -> dict[str, Any]:
    row = rows.get(service)
    if row is None:
        raise CheckFailed(f"{service}: container not found")
    return row


def container_rows() -> dict[str, dict[str, Any]]:
    """`docker compose ps --all` as {service: row}, tolerating array or NDJSON output."""
    out = compose("ps", "--all", "--format", "json", capture=True).stdout.strip()
    if not out:
        return {}
    try:
        parsed = json.loads(out)
        rows = parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        rows = [json.loads(line) for line in out.splitlines() if line.strip()]
    return {row["Service"]: row for row in rows}


def published_address(service: str, container_port: int) -> str:
    result = compose("port", service, str(container_port), capture=True)
    address = result.stdout.strip()
    expect(result.returncode == 0 and address, f"{service}: port {container_port} not published")
    return address


def http(method: str, url: str, body: object | None = None) -> tuple[int, dict[str, str], Any]:
    # URLs are always "http://" plus an address reported by `docker compose port`.
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            status, headers, raw = response.status, response.headers, response.read()
    except urllib.error.HTTPError as err:
        status, headers, raw = err.code, err.headers, err.read()
    lowered = {key.lower(): value for key, value in headers.items()}
    try:
        payload: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw.decode("utf-8", errors="replace")
    return status, lowered, payload


class Results:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, name: str, check: Callable[[], None]) -> None:
        try:
            check()
        except (CheckFailed, OSError, KeyError, IndexError, TypeError, ValueError) as exc:
            print(f"  FAIL  {name}\n        {type(exc).__name__}: {exc}")
            self.failures.append(name)
        else:
            print(f"  ok    {name}")


def run(*, bring_down: bool = False) -> bool:
    print("==> docker compose up --build --wait")
    up = compose("up", "-d", "--build", "--wait", "--wait-timeout", str(UP_TIMEOUT_SECONDS))
    if up.returncode != 0:
        print("error: the stack did not become healthy.")
        _dump_diagnostics()
        return False

    print("\n==> checks")
    results = Results()
    rows = container_rows()

    def services_healthy() -> None:
        for service in PUBLISHED_PORTS:
            row = row_for(rows, service)
            expect(row["State"] == "running", f"{service}: state is {row['State']}")
            expect(row.get("Health") == "healthy", f"{service}: health is {row.get('Health')!r}")

    def migrations_applied() -> None:
        row = row_for(rows, ONE_SHOT)
        expect(row["State"] == "exited", f"{ONE_SHOT}: state is {row['State']}")
        expect(row.get("ExitCode") == 0, f"{ONE_SHOT}: exit code {row.get('ExitCode')}")

    def loopback_only() -> None:
        for service, port in PUBLISHED_PORTS.items():
            address = published_address(service, port)
            expect(address.startswith("127.0.0.1:"), f"{service} is published on {address}")

    results.check("all six services are running and healthy", services_healthy)
    results.check("migrate job exited 0", migrations_applied)
    results.check("every published port is bound to 127.0.0.1", loopback_only)

    try:
        gateway = "http://" + published_address("gateway", 8080)
        control_api = "http://" + published_address("control-api", 8081)
        web = "http://" + published_address("web", 3000)
    except CheckFailed as exc:
        print(f"  FAIL  could not find published ports: {exc}")
        _dump_diagnostics()
        return False

    def gateway_health() -> None:
        status, _, body = http("GET", f"{gateway}/health/live")
        expect((status, body) == (200, {"service": "gateway", "status": "ok"}), (status, body))
        status, _, body = http("GET", f"{gateway}/health/ready")
        expect(status == 200 and body["status"] == "ok", (status, body))

    def control_api_health() -> None:
        status, _, body = http("GET", f"{control_api}/health/ready")
        expect(status == 200 and body["status"] == "ok", (status, body))
        expect(body["checks"] == {"database": "ok", "migrations": "ok"}, body)

    def web_shows_real_health() -> None:
        status, _, page = http("GET", f"{web}/")
        expect(status == 200 and "Tenax" in page, f"GET / returned {status}")
        status, _, body = http("GET", f"{web}/api/status")
        expect(status == 200, f"GET /api/status returned {status}")
        states = {service["id"]: service["state"] for service in body["services"]}
        expect(states == {"gateway": "ok", "control-api": "ok"}, states)

    def documented_request() -> None:
        request_body = json.loads(REQUEST_FILE.read_text(encoding="utf-8"))
        status, headers, body = http("POST", f"{gateway}/v1/chat/completions", request_body)
        expect(status == 200, (status, body))
        expect(headers.get("x-tenax-request-id", "").startswith("req_"), headers)
        expect(body["object"] == "chat.completion", body)
        # The id can only come from mock-llm: the gateway never invents a completion.
        expect(body["id"].startswith("chatcmpl-mock-"), body["id"])
        message = body["choices"][0]["message"]
        expect(message["role"] == "assistant", message)
        expect(isinstance(message["content"], str) and message["content"], message)
        usage = body["usage"]
        expect(usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], usage)

    def invalid_request() -> None:
        status, headers, body = http(
            "POST", f"{gateway}/v1/chat/completions", {"model": "tenax/auto"}
        )
        expect(status == 400, (status, body))
        error = body["error"]
        expect(error["code"] == "INVALID_REQUEST" and error["retryable"] is False, error)
        expect(error["request_id"] == headers.get("x-tenax-request-id"), (error, headers))

    results.check("gateway /health/live and /health/ready", gateway_health)
    results.check("control API ready, database migrated", control_api_health)
    results.check("web serves a page and reports both services ok", web_shows_real_health)
    results.check("documented chat request returns the mock's response", documented_request)
    results.check("invalid request returns the 400 error envelope", invalid_request)

    passed = not results.failures
    print("\n" + ("smoke test passed" if passed else f"smoke test FAILED: {results.failures}"))
    if not passed:
        _dump_diagnostics()

    if bring_down:
        print("\n==> docker compose down --volumes")
        compose("down", "--volumes", "--remove-orphans")
    return passed


def _dump_diagnostics() -> None:
    print("\n==> docker compose ps --all", file=sys.stderr)
    compose("ps", "--all")
    print("\n==> docker compose logs --tail 40", file=sys.stderr)
    compose("logs", "--tail", "40")
