"""End-to-end smoke test of the Compose stack.

Brings the stack up, waits for every health check, then exercises the gateway
the way a client would: the documented request, streaming, authentication
failures, the failure fixtures, a client disconnect, the official OpenAI SDK,
and (with ``--local-llm``) a real model on the developer's machine. Standard
library only; run it through ``tasks.py smoke``.

Checks use ``expect`` rather than ``assert`` so they still run under
``python -O``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
REQUEST_FILE = ROOT / "docs" / "api" / "chat-completions.request.json"
SDK_CHECK = ROOT / "scripts" / "sdk_check.py"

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
ONE_SHOTS = ("migrate", "seed")
UP_TIMEOUT_SECONDS = 300
FIXED_CONTENT = "This is a deterministic response from mock-llm."
MESSAGES = [{"role": "user", "content": "Say hello."}]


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


def dev_api_key() -> str:
    """The key the seed job registers, as Compose resolves it (so .env overrides count)."""
    result = compose("config", "--format", "json", capture=True)
    expect(result.returncode == 0, "docker compose config failed")
    config = json.loads(result.stdout)
    return str(config["services"]["seed"]["environment"]["DEV_SEED_API_KEY"])


def http(
    method: str,
    url: str,
    body: object | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    # URLs are always "http://" plus an address reported by `docker compose port`.
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            status, response_headers, raw = response.status, response.headers, response.read()
    except urllib.error.HTTPError as err:
        status, response_headers, raw = err.code, err.headers, err.read()
    lowered = {key.lower(): value for key, value in response_headers.items()}
    try:
        payload: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw.decode("utf-8", errors="replace")
    return status, lowered, payload


def post_stream(
    url: str,
    body: object,
    headers: dict[str, str],
    *,
    stop_after: int | None = None,
) -> tuple[int, dict[str, str], list[str], Any]:
    """POST and read server-sent events as they arrive.

    Returns (status, headers, data payloads, json body for a non-SSE response).
    ``stop_after`` closes the connection after that many events, which is how a
    client that goes away looks to the gateway.
    """
    request = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        response = urllib.request.urlopen(request, timeout=30)  # noqa: S310
    except urllib.error.HTTPError as err:
        lowered = {key.lower(): value for key, value in err.headers.items()}
        return err.code, lowered, [], json.loads(err.read() or b"null")

    lowered = {key.lower(): value for key, value in response.headers.items()}
    events: list[str] = []
    try:
        while stop_after is None or len(events) < stop_after:
            line = response.readline()
            if not line:
                break
            text = line.decode("utf-8").rstrip("\r\n")
            if text.startswith("data: "):
                events.append(text[len("data: ") :])
    finally:
        response.close()
    return response.status, lowered, events, None


def event_content(events: list[str]) -> str:
    parts: list[str] = []
    for event in events:
        if event == "[DONE]":
            continue
        payload = json.loads(event)
        for choice in payload.get("choices", []):
            parts.append(choice.get("delta", {}).get("content") or "")
    return "".join(parts)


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


def run(*, bring_down: bool = False, local_llm: bool = False) -> bool:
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

    def one_shots_succeeded() -> None:
        for job in ONE_SHOTS:
            row = row_for(rows, job)
            expect(row["State"] == "exited", f"{job}: state is {row['State']}")
            expect(row.get("ExitCode") == 0, f"{job}: exit code {row.get('ExitCode')}")

    def loopback_only() -> None:
        for service, port in PUBLISHED_PORTS.items():
            address = published_address(service, port)
            expect(address.startswith("127.0.0.1:"), f"{service} is published on {address}")

    results.check("all six services are running and healthy", services_healthy)
    results.check("migrate and seed jobs exited 0", one_shots_succeeded)
    results.check("every published port is bound to 127.0.0.1", loopback_only)

    try:
        gateway = "http://" + published_address("gateway", 8080)
        control_api = "http://" + published_address("control-api", 8081)
        web = "http://" + published_address("web", 3000)
        mock = "http://" + published_address("mock-llm", 8090)
        key = dev_api_key()
    except CheckFailed as exc:
        print(f"  FAIL  could not find published ports: {exc}")
        _dump_diagnostics()
        return False

    chat = f"{gateway}/v1/chat/completions"
    auth = {"Authorization": f"Bearer {key}"}
    documented = json.loads(REQUEST_FILE.read_text(encoding="utf-8"))

    def error_of(status: int, body: Any, expected_status: int, code: str) -> dict[str, Any]:
        expect(status == expected_status, (status, body))
        error: dict[str, Any] = body["error"]
        expect(error["code"] == code, error)
        expect(str(error["request_id"]).startswith("req_"), error)
        return error

    # --- health ---------------------------------------------------------

    def gateway_health() -> None:
        status, _, body = http("GET", f"{gateway}/health/live")
        expect((status, body) == (200, {"service": "gateway", "status": "ok"}), (status, body))
        status, _, body = http("GET", f"{gateway}/health/ready")
        expect(status == 200 and body["checks"] == {"database": "ok"}, (status, body))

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

    # --- authentication -------------------------------------------------

    def missing_key() -> None:
        status, headers, body = http("POST", chat, documented)
        error_of(status, body, 401, "UNAUTHORIZED")
        expect(headers.get("www-authenticate") == "Bearer", headers)

    def wrong_key() -> None:
        wrong = {"Authorization": "Bearer tx_test_" + "z" * 40}
        status, _, body = http("POST", chat, documented, wrong)
        error_of(status, body, 401, "UNAUTHORIZED")

    # --- the documented request ----------------------------------------

    def documented_request() -> None:
        status, headers, body = http("POST", chat, documented, auth)
        expect(status == 200, (status, body))
        expect(headers.get("x-tenax-request-id", "").startswith("req_"), headers)
        expect(body["object"] == "chat.completion", body)
        # The id can only come from mock-llm: the gateway never invents a completion.
        expect(body["id"].startswith("chatcmpl-mock-"), body["id"])
        message = body["choices"][0]["message"]
        expect(message == {"role": "assistant", "content": FIXED_CONTENT}, message)
        usage = body["usage"]
        expect(usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"], usage)

    def models_listing() -> None:
        status, _, body = http("GET", f"{gateway}/v1/models", headers=auth)
        expect(status == 200 and body["object"] == "list", (status, body))
        ids = {model["id"] for model in body["data"]}
        expect({"tenax/auto", "tenax/classify", "mock-ok"} <= ids, sorted(ids))

    def task_class_in_the_model_name() -> None:
        status, _, body = http("POST", chat, {**documented, "model": "tenax/classify"}, auth)
        expect(status == 200, (status, body))
        status, _, body = http("POST", chat, {**documented, "model": "tenax/nonsense"}, auth)
        error_of(status, body, 404, "UNKNOWN_MODEL_ALIAS")

    def invalid_request() -> None:
        status, headers, body = http("POST", chat, {"model": "tenax/auto"}, auth)
        error = error_of(status, body, 400, "INVALID_REQUEST")
        expect(error["retryable"] is False, error)
        expect(error["request_id"] == headers.get("x-tenax-request-id"), (error, headers))

    # --- streaming ------------------------------------------------------

    def streaming() -> None:
        body = {**documented, "stream": True, "stream_options": {"include_usage": True}}
        status, headers, events, _ = post_stream(chat, body, auth)
        expect(status == 200, status)
        expect(headers["content-type"].startswith("text/event-stream"), headers)
        expect(events[-1] == "[DONE]", events[-3:])
        expect(event_content(events) == FIXED_CONTENT, event_content(events))
        expect("usage" in json.loads(events[-2]), events[-2])

    def pre_stream_failure_is_json() -> None:
        body = {**documented, "model": "mock-503", "stream": True}
        status, _, events, payload = post_stream(chat, body, auth)
        expect(events == [], events)  # no SSE at all: a plain JSON error
        error_of(status, payload, 503, "UPSTREAM_UNAVAILABLE")

    def interrupted_streams_end_with_an_error_not_done() -> None:
        for model in ("mock-stream-interrupt", "mock-stream-no-done"):
            body = {**documented, "model": model, "stream": True}
            status, _, events, _ = post_stream(chat, body, auth)
            expect(status == 200, (model, status))
            expect("[DONE]" not in events, (model, events))
            expect(event_content(events[:-1]).startswith("This is"), (model, events))
            error = json.loads(events[-1])["error"]
            expect(error["code"] == "STREAM_INTERRUPTED", (model, error))

    def client_disconnect_reaches_the_upstream() -> None:
        http("POST", f"{mock}/_mock/reset")
        body = {**documented, "model": "mock-stream-slow", "stream": True}
        _, _, events, _ = post_stream(chat, body, auth, stop_after=2)  # then hang up
        expect(len(events) == 2, events)
        deadline = time.monotonic() + 10
        stats: dict[str, int] = {}
        while time.monotonic() < deadline:
            stats = http("GET", f"{mock}/_mock/stats")[2]
            if stats["stream_disconnects"] >= 1:
                return
            time.sleep(0.2)
        raise CheckFailed(f"the upstream never saw the disconnect: {stats}")

    # --- upstream failures ---------------------------------------------

    def upstream_failures_map_to_the_contract() -> None:
        cases = [
            ("mock-503", 503, "UPSTREAM_UNAVAILABLE", True),
            ("mock-429", 503, "UPSTREAM_UNAVAILABLE", True),
            ("mock-400", 502, "UPSTREAM_REJECTED", False),
            ("mock-malformed", 502, "UPSTREAM_REJECTED", False),
            ("mock-slow", 504, "UPSTREAM_TIMEOUT", True),
        ]
        for model, expected_status, code, retryable in cases:
            status, headers, body = http("POST", chat, {**documented, "model": model}, auth)
            error = error_of(status, body, expected_status, code)
            expect(error["retryable"] is retryable, (model, error))
            expect("mock-llm" not in json.dumps(body), (model, body))  # no upstream detail
        status, headers, _ = http("POST", chat, {**documented, "model": "mock-429"}, auth)
        expect(headers.get("retry-after") == "1", headers)

    def unsupported_features_are_refused() -> None:
        tools = {**documented, "tools": [{"type": "function", "function": {"name": "f"}}]}
        status, _, body = http("POST", chat, tools, auth)
        error_of(status, body, 400, "UNSUPPORTED_FEATURE")
        no_stream = {**documented, "model": "mock-no-streaming", "stream": True}
        status, _, body = http("POST", chat, no_stream, auth)
        error_of(status, body, 400, "UNSUPPORTED_FEATURE")

    # --- the official SDK -----------------------------------------------

    def official_sdk() -> None:
        uv = shutil.which("uv")
        expect(uv is not None, "uv is needed to run the SDK check")
        command = [
            str(uv), "run", "--frozen", "--project", "services/gateway",
            "python", str(SDK_CHECK), "--base-url", f"{gateway}/v1",
        ]  # fmt: skip
        env = {**os.environ, "TENAX_API_KEY": key}
        result = subprocess.run(
            command, cwd=ROOT, env=env, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            raise CheckFailed("\n" + (result.stdout + result.stderr).strip())
        for line in result.stdout.splitlines():
            print(line)

    # --- a real model (optional) ---------------------------------------

    def real_local_model() -> None:
        prompt = [{"role": "user", "content": "Reply with exactly one word: pong"}]
        body = {"model": "local", "messages": prompt, "max_tokens": 16, "temperature": 0}
        status, _, payload = http("POST", chat, body, auth)
        expect(status == 200, (status, payload))
        content = payload["choices"][0]["message"]["content"]
        expect(isinstance(content, str) and content.strip(), payload)
        usage = payload["usage"]
        expect(usage["total_tokens"] > 0, usage)

        streamed = {**body, "stream": True, "stream_options": {"include_usage": True}}
        status, _, events, _ = post_stream(chat, streamed, auth)
        expect(status == 200 and events[-1] == "[DONE]", (status, events[-3:]))
        expect(event_content(events).strip(), events)

    results.check("gateway /health/live and /health/ready", gateway_health)
    results.check("control API ready, database migrated", control_api_health)
    results.check("web serves a page and reports both services ok", web_shows_real_health)
    results.check("a missing key is a 401 with WWW-Authenticate", missing_key)
    results.check("a wrong key is a 401", wrong_key)
    results.check("documented chat request returns the mock's response", documented_request)
    results.check("GET /v1/models lists the project's aliases", models_listing)
    results.check(
        "tenax/<task-class> resolves; an unknown class is a 404", task_class_in_the_model_name
    )
    results.check("invalid request returns the 400 error envelope", invalid_request)
    results.check("streaming relays chunks, usage and [DONE]", streaming)
    results.check(
        "an upstream failure before the first chunk is a JSON error", pre_stream_failure_is_json
    )
    results.check(
        "a stream that breaks ends with an error event, never [DONE]",
        interrupted_streams_end_with_an_error_not_done,
    )
    results.check(
        "a client disconnect closes the upstream stream", client_disconnect_reaches_the_upstream
    )
    results.check(
        "upstream failures map to the documented errors", upstream_failures_map_to_the_contract
    )
    results.check("unsupported features are refused, not dropped", unsupported_features_are_refused)
    results.check("the official OpenAI SDK works against the gateway", official_sdk)
    if local_llm:
        results.check("a real local model answers, streamed and not", real_local_model)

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
