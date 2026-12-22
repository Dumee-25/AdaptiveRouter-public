"""End-to-end smoke test of the Compose stack.

Brings the stack up, waits for every health check, then exercises the gateway
the way a client would: the documented request, streaming, authentication
failures, the failure fixtures, a client disconnect, the official OpenAI SDK,
and (with ``--local-llm``) a real model on the developer's machine.

Phase 2 adds routing: three different workloads get different choices for
stated reasons, a refusal explains itself, a policy change applies to the next
request, observe mode records a shadow decision without calling an upstream, and
the decision records are read back from the real PostgreSQL schema.

Phase 3 adds Connect: the catalog and the provider credentials live in the
database, so the checks prove that the credential reaching the provider is the
one stored sealed (and that nothing else holds it), and that signed-in members of
two organizations configure and use providers without reaching each other's.

Phase 4 adds resilience and governed spend (``smoke_resilience.py``): a native
Anthropic-style provider, fallback before the first byte, circuit breakers, key
limits, budgets under concurrent requests, metering, and a Redis outage.

Phase 5 adds Insights (``smoke_insights.py``): what the control API and the
console show about that traffic is read back and compared with the rows in
PostgreSQL, as each organization and role.

Phase 6 adds Tenax Lab (``smoke_lab.py``): benchmarks run by the Lab worker and read
back against their rows, reproducibility and the simulated/replayed/live labels, an
evaluation run whose stored result changes what a quality-gated policy admits (seen
through a routed request and its stored decision), refusals, and the console's Lab
pages.

Phase 8 adds adaptive quality optimisation (``smoke_adaptive.py``): canaries with their
automatic rollback, approved live shadow calls, a held-out comparison recomputed from its
rows, and calibration.
Standard library only; run it through ``tasks.py smoke``.

Checks use ``expect`` rather than ``assert`` so they still run under
``python -O``.
"""

from __future__ import annotations

import hashlib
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

from smoke_adaptive import Context as AdaptiveContext
from smoke_adaptive import adaptive_checks
from smoke_connect import Context as ConnectContext
from smoke_connect import connect_checks
from smoke_hardening import Context as HardeningContext
from smoke_hardening import hardening_checks
from smoke_insights import Context as InsightsContext
from smoke_insights import insights_checks
from smoke_lab import Context as LabContext
from smoke_lab import lab_checks
from smoke_resilience import Context as ResilienceContext
from smoke_resilience import resilience_checks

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
# Long-running services with a health check that publish no port.
UNPUBLISHED = ("lab-worker",)
ONE_SHOTS = ("migrate", "seed")
UP_TIMEOUT_SECONDS = 300
FIXED_CONTENT = "This is a deterministic response from mock-llm."
MESSAGES = [{"role": "user", "content": "Say hello."}]
# The developer's own Ollama, as seen from the host running this script (the stack
# reaches the same server as host.docker.internal:11434). Local models only.
OLLAMA_URL = os.environ.get("TENAX_OLLAMA_URL", "http://127.0.0.1:11434")
LOCAL_MODEL = "llama3.2:latest"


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


def compose(
    *args: str, capture: bool = False, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_docker(), "compose", *args],
        cwd=ROOT,
        text=True,
        capture_output=capture,
        input=stdin,
        check=False,
    )


def sql(query: str, **variables: str) -> str:
    """Run one query in the postgres container and return its rows, unaligned.

    This is how the smoke test reads what the gateway wrote: the real schema,
    through the database's own client, not through the gateway. Values go in as
    psql variables (``:'name'`` in the query), never spliced into the SQL text.
    """
    flags = [item for name, value in variables.items() for item in ("-v", f"{name}={value}")]
    result = compose(
        "exec", "-T", "postgres", "sh", "-c",
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1 "$@" -f -',
        "sh", *flags,
        capture=True,
        stdin=query,
    )  # fmt: skip
    expect(result.returncode == 0, f"psql failed: {(result.stdout + result.stderr).strip()}")
    return result.stdout.strip()


def stored_anywhere(text: str) -> bool:
    """Whether a text appears anywhere in the database's data.

    Dumps every table's rows (``pg_dump --data-only``) inside the postgres container
    and searches them: how the smoke test proves that something was never stored.
    """
    # bytes, not text: the dump is UTF-8 whatever this machine's locale is
    result = subprocess.run(
        [_docker(), "compose", "exec", "-T", "postgres", "sh", "-c",
         'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --data-only --no-owner'],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )  # fmt: skip
    expect(result.returncode == 0, f"pg_dump failed: {result.stderr.decode(errors='replace')}")
    return text.encode() in result.stdout


def sql_eventually(
    query: str, *, until: Callable[[str], bool], seconds: float = 10.0, **variables: str
) -> str:
    """Decisions are written off the request, so poll briefly for the row."""
    deadline = time.monotonic() + seconds
    last = ""
    while time.monotonic() < deadline:
        last = sql(query, **variables)
        if until(last):
            return last
        time.sleep(0.25)
    raise CheckFailed(f"no result in {seconds:.0f}s; last answer: {last!r}")


def policy_cli(*args: str) -> str:
    """The operator tool, run inside the control-api image."""
    result = compose(
        "run", "--rm", "--no-deps", "-T", "control-api", "python", "-m", "app.policy_cli", *args,
        capture=True,
    )  # fmt: skip
    expect(result.returncode == 0, f"policy_cli {' '.join(args)}: {result.stdout}{result.stderr}")
    return result.stdout.strip()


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


def service_environment(service: str) -> dict[str, str]:
    """A service's environment as Compose resolves it (so .env overrides count)."""
    result = compose("config", "--format", "json", capture=True)
    expect(result.returncode == 0, "docker compose config failed")
    config = json.loads(result.stdout)
    return {key: str(value) for key, value in config["services"][service]["environment"].items()}


def seed_setting(name: str) -> str:
    """A value the seed job runs with."""
    return service_environment("seed")[name]


def dev_api_key() -> str:
    """The key the seed job registers."""
    return seed_setting("DEV_SEED_API_KEY")


def fingerprint(secret: str) -> str:
    """How mock-llm labels a credential it accepted (never the credential itself)."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]


def http(
    method: str,
    url: str,
    body: object | None = None,
    headers: dict[str, str] | None = None,
    *,
    timeout: float = 30,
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
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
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
        for service in (*PUBLISHED_PORTS, *UNPUBLISHED):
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

    results.check("all seven services are running and healthy", services_healthy)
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
        expected = {"database": "ok", "routing": "ok", "coordination": "ok"}
        expect(status == 200 and body["checks"] == expected, (status, body))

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

    # --- routing (Phase 2) ----------------------------------------------

    # A long document: about 10k tokens, more than any pool member but one can hold.
    long_document = "The quarterly support report covers many tickets. " * 800
    workloads: dict[str, dict[str, Any]] = {}

    def decision_for(request_id: str) -> dict[str, Any]:
        """The stored explanation of one request, read from the database."""
        raw = sql_eventually(
            "SELECT candidate_snapshot::text FROM routing_decisions WHERE request_id = :'rid'",
            until=bool,
            rid=request_id,
        )
        decision: dict[str, Any] = json.loads(raw)
        return decision

    def reasons_by_alias(decision: dict[str, Any]) -> dict[str, list[str]]:
        return {c["deployment"]: c.get("reasons", []) for c in decision["candidates"]}

    def route(body: dict[str, Any], **headers: str) -> tuple[int, dict[str, str], Any]:
        return http("POST", chat, body, {**auth, **headers})

    def routing_headers_and_the_stored_decision() -> None:
        status, headers, _ = route({**documented, "model": "tenax/auto"})
        expect(status == 200, status)
        expect(headers["x-tenax-route-id"].startswith("rt_"), headers)
        # A persistent dev database may have a later version active than the first.
        expect(headers["x-tenax-policy-version"].startswith("balanced-support@"), headers)
        expect(headers["x-tenax-model"] == "mock-fast", headers)  # dev stack exposes this
        expect(headers["x-tenax-provider"] == "mock", headers)

        decision = decision_for(headers["x-tenax-request-id"])
        expect(decision["selected_deployment"] == "mock-fast", decision)
        expect(decision["selection_reason"] == "HIGHEST_ELIGIBLE_WEIGHTED_SCORE", decision)
        expect(decision["policy"]["name"] == "balanced-support", decision)
        expect(len(decision["candidates"]) == 4, decision)
        expect(decision["margin"]["runner_up_deployment"], decision)
        expect("flip_conditions" in decision["margin"], decision["margin"])

    def three_workloads_get_three_different_choices() -> None:
        short = [{"role": "user", "content": "Is this ticket a refund request? Order 4471."}]
        workloads["classify"] = {"model": "tenax/classify", "messages": short, "max_tokens": 20}
        workloads["document"] = {
            "model": "tenax/summarize",
            "messages": [{"role": "user", "content": long_document}],
            "max_tokens": 200,
        }
        workloads["bulk"] = {
            "model": "tenax/summarize",
            "messages": [{"role": "user", "content": "Summarise: the printer is out of toner."}],
            "max_tokens": 40,
        }
        chosen: dict[str, str] = {}
        for name, body in workloads.items():
            policy = {"x-tenax-policy": "cheapest"} if name == "bulk" else {}
            status, headers, payload = route(body, **policy)
            request_id = headers["x-tenax-request-id"]
            if name == "bulk":
                # Cheapest means the local model. Without Ollama running the routed
                # call fails upstream (503), and a model that is not loaded yet can
                # time out (504); failover is Phase 4. The choice is the point.
                expect(status in (200, 503, 504), (status, payload))
                if local_llm:  # the model was warmed up first: it must answer
                    expect(status == 200, (status, payload))
            else:
                expect(status == 200, (name, status, payload))
            chosen[name] = str(decision_for(request_id)["selected_deployment"])

        expect(
            chosen == {"classify": "mock-fast", "document": "mock-premium", "bulk": "local"},
            chosen,
        )

    def the_reasons_are_the_hard_constraints() -> None:
        _, headers, _ = route(workloads["classify"])
        reasons = reasons_by_alias(decision_for(headers["x-tenax-request-id"]))
        expect(reasons["local"] == ["QUALITY_GATE_FAILED"], reasons)  # 0.91 is below the 0.95 bar
        expect(reasons["mock-economy"] == ["QUALITY_EVALUATION_STALE"], reasons)  # older set
        expect(reasons["mock-fast"] == [] and reasons["mock-premium"] == [], reasons)

        _, headers, _ = route(workloads["document"])
        reasons = reasons_by_alias(decision_for(headers["x-tenax-request-id"]))
        for alias in ("mock-economy", "mock-fast", "local"):
            expect("CONTEXT_WINDOW_EXCEEDED" in reasons[alias], (alias, reasons))
        expect(reasons["mock-premium"] == [], reasons)

    def nothing_eligible_is_explained_and_costs_nothing() -> None:
        http("POST", f"{mock}/_mock/reset")
        body = {**documented, "max_tokens": 5_000_000}  # beyond every deployment's limit
        status, _, payload = route(body)
        error = error_of(status, payload, 422, "NO_ELIGIBLE_DEPLOYMENT")
        expect(error["retryable"] is False, error)
        expect("MAX_TOKENS_EXCEEDS_LIMIT" in error["message"], error)
        expect(
            http("GET", f"{mock}/_mock/stats")[2]["requests_total"] == 0,
            "an upstream call was made",
        )

    def an_unknown_policy_is_a_404() -> None:
        status, _, payload = route(documented, **{"x-tenax-policy": "no-such-policy"})
        error_of(status, payload, 404, "POLICY_NOT_FOUND")
        status, _, payload = route(documented, **{"x-tenax-policy": "Not A Policy"})
        error_of(status, payload, 400, "INVALID_REQUEST")

    def a_policy_change_applies_to_the_next_request() -> None:
        # The operator tool moves a pointer; the gateway is not restarted or told. It is
        # pointed at the seeded project explicitly: once anyone has used the console, or this
        # test has run before against the same database, there is more than one project.
        project = sql(
            "SELECT DISTINCT project_id FROM virtual_api_keys WHERE name = 'dev seed key'"
        )
        expect(project != "" and "\n" not in project, f"no single seeded project: {project!r}")
        try:
            policy_cli("default", "fastest", "--project", project)
            _, headers, _ = route({**documented, "model": "tenax/auto"})
            expect(headers["x-tenax-policy-version"].startswith("fastest@"), headers)
        finally:
            policy_cli("default", "balanced-support", "--project", project)
        _, headers, _ = route({**documented, "model": "tenax/auto"})
        expect(headers["x-tenax-policy-version"].startswith("balanced-support@"), headers)

    def observe_mode_records_a_shadow_decision_without_calling_an_upstream() -> None:
        http("POST", f"{mock}/_mock/reset")
        status, headers, _ = route({**documented, "model": "tenax/auto"})
        expect(status == 200, status)
        request_id = headers["x-tenax-request-id"]

        row = sql_eventually(
            "SELECT would_select_alias || '|' || served_alias || '|' || "
            "coalesce(predicted_latency_ms::text, '') "
            "FROM shadow_decisions WHERE request_id = :'rid'",
            until=bool,
            rid=request_id,
        )
        would, served, latency = row.split("|")
        expect(served == "mock-fast", row)  # the served route is the weighted policy's
        expect(would == "local", row)  # what the cheapest shadow policy would have chosen
        expect(latency != "", row)
        # One request in, one call out: the shadow evaluation called nothing.
        expect(http("GET", f"{mock}/_mock/stats")[2]["requests_total"] == 1, "shadow made a call")

    def decisions_hold_no_request_content() -> None:
        leaked = sql(
            "SELECT count(*) FROM routing_decisions "
            "WHERE candidate_snapshot::text LIKE '%refund request%' "
            "OR candidate_snapshot::text LIKE '%quarterly support report%' "
            "OR candidate_snapshot::text LIKE '%toner%'"
        )
        expect(leaked == "0", f"{leaked} decision records contain request content")
        leaked = sql(
            "SELECT count(*) FROM shadow_decisions "
            "WHERE candidate_snapshot::text LIKE '%refund request%'"
        )
        expect(leaked == "0", f"{leaked} shadow records contain request content")

    def output_lengths_are_learned_from_reported_usage() -> None:
        row = sql_eventually(
            "SELECT s.sample_count || '|' || s.rolling_average FROM output_token_stats s "
            "JOIN deployments d ON d.id = s.deployment_id "
            "WHERE s.task_class = 'general' AND d.name = 'mock-fast'",
            until=bool,
        )
        count, average = row.split("|")
        expect(int(count) >= 1, row)
        expect(float(average) == 8.0, row)  # the mock always reports 8 completion tokens

    def published_policy_versions_cannot_be_edited() -> None:
        before = sql(
            "SELECT count(*) || ':' || md5(string_agg(document::text, ',' ORDER BY id::text))"
            " FROM routing_policy_versions"
        )
        result = compose(
            "exec", "-T", "postgres", "sh", "-c",
            'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c '
            "\"UPDATE routing_policy_versions SET document = '{}'::jsonb\"",
            capture=True,
        )  # fmt: skip
        output = result.stdout + result.stderr
        expect(result.returncode != 0 and "immutable" in output, output)
        after = sql(
            "SELECT count(*) || ':' || md5(string_agg(document::text, ',' ORDER BY id::text))"
            " FROM routing_policy_versions"
        )
        expect(after == before, "published versions changed")

    # --- credentials (Phase 3) -------------------------------------------

    def the_provider_receives_the_credential_sealed_in_the_database() -> None:
        # Every call the checks above made carried a key: mock-llm refuses calls
        # without an accepted one. It saw exactly one credential, and it is the one
        # the seed sealed for the provider account. The gateway's environment has
        # no provider credential at all.
        provider_key = seed_setting("DEV_MOCK_PROVIDER_KEY")
        seen = http("GET", f"{mock}/_mock/credentials")[2]
        expect(set(seen) == {fingerprint(provider_key)}, seen)
        expect(http("GET", f"{mock}/_mock/stats")[2]["unauthorized_total"] == 0, "calls refused")

    def no_provider_credential_is_in_the_gateways_environment() -> None:
        provider_key = seed_setting("DEV_MOCK_PROVIDER_KEY")
        result = compose("exec", "-T", "gateway", "env", capture=True)
        expect(result.returncode == 0, result.stderr)
        expect(provider_key not in result.stdout, "the gateway's environment holds a credential")
        expect("MOCK_ACCEPTED_API_KEYS" not in result.stdout, "the gateway knows the mock's keys")

    def the_database_holds_credentials_sealed_never_plain() -> None:
        provider_key = seed_setting("DEV_MOCK_PROVIDER_KEY")
        plain = sql(
            "SELECT count(*) FROM provider_accounts "
            "WHERE position(convert_to(:'secret', 'UTF8') in secret_sealed) > 0",
            secret=provider_key,
        )
        expect(plain == "0", f"{plain} provider accounts hold the credential in the clear")
        sealed = sql(
            "SELECT count(*) FROM provider_accounts WHERE secret_sealed IS NOT NULL "
            "AND convert_from(substring(secret_sealed from 1 for 4), 'UTF8') <> 'TXV1'"
        )
        expect(sealed == "0", f"{sealed} credentials are not in the sealed format")
        stored = sql("SELECT count(*) FROM provider_accounts WHERE secret_sealed IS NOT NULL")
        expect(int(stored) >= 1, "the seeded provider account has no stored credential")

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

    def local_model_is_loaded() -> None:
        """Load the model before anything times it, so a cold start is not a failure."""
        body = {"model": LOCAL_MODEL, "prompt": "", "stream": False, "keep_alive": "15m"}
        try:
            status, _, payload = http("POST", f"{OLLAMA_URL}/api/generate", body, timeout=240)
        except OSError as exc:
            raise CheckFailed(
                f"Ollama is not reachable at {OLLAMA_URL} ({exc}); start it, "
                "or run the smoke test without --local-llm"
            ) from exc
        expect(status == 200, (status, payload))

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

    if local_llm:
        results.check("the local model is loaded (warm-up)", local_model_is_loaded)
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
    results.check(
        "tenax/auto is routed; the route and its stored decision are visible",
        routing_headers_and_the_stored_decision,
    )
    results.check(
        "three different workloads get three different choices",
        three_workloads_get_three_different_choices,
    )
    results.check(
        "the choices rest on hard constraints: quality gate, staleness, context window",
        the_reasons_are_the_hard_constraints,
    )
    results.check(
        "a request nothing can serve is a 422 that says why, with no upstream call",
        nothing_eligible_is_explained_and_costs_nothing,
    )
    results.check("an unknown or malformed x-tenax-policy is refused", an_unknown_policy_is_a_404)
    results.check(
        "moving the default policy applies to the next request, no restart",
        a_policy_change_applies_to_the_next_request,
    )
    results.check(
        "observe mode stores a shadow decision and makes no upstream call",
        observe_mode_records_a_shadow_decision_without_calling_an_upstream,
    )
    results.check(
        "decision records never contain request content", decisions_hold_no_request_content
    )
    results.check(
        "output lengths are learned from provider-reported usage",
        output_lengths_are_learned_from_reported_usage,
    )
    results.check(
        "a published policy version cannot be changed in the database",
        published_policy_versions_cannot_be_edited,
    )
    results.check(
        "the provider is called with the credential sealed in the database, and no other",
        the_provider_receives_the_credential_sealed_in_the_database,
    )
    results.check(
        "the gateway's environment holds no provider credential",
        no_provider_credential_is_in_the_gateways_environment,
    )
    results.check(
        "stored credentials are sealed blobs, never plaintext",
        the_database_holds_credentials_sealed_never_plain,
    )
    # --- Phase 3: Connect and multitenancy ---------------------------------------------------
    # Two organizations, each with its own credentials, models, policy and key. The mock
    # upstream accepts two provider keys so each organization can have a different one.
    accepted = service_environment("mock-llm")["MOCK_ACCEPTED_API_KEYS"].split(",")
    expect(len(accepted) >= 2, "mock-llm should accept a second provider key")
    people = connect_checks(
        ConnectContext(
            web=web,
            control_api=control_api,
            gateway=gateway,
            mock=mock,
            alice_virtual_key=key,
            admin_email=seed_setting("DEV_ADMIN_EMAIL"),
            admin_password=seed_setting("DEV_ADMIN_PASSWORD"),
            first_provider_key=seed_setting("DEV_MOCK_PROVIDER_KEY"),
            second_provider_key=accepted[1],
            expect=expect,
            http=http,
            sql=sql,
            fingerprint=fingerprint,
        ),
        results.check,
    )

    # --- Phase 4: resilience and governed spend -------------------------------------------
    def service(action: str, name: str) -> bool:
        return compose(action, name, capture=True).returncode == 0

    traffic = resilience_checks(
        ResilienceContext(
            control_api=control_api,
            gateway=gateway,
            dev_key=key,
            admin_email=seed_setting("DEV_ADMIN_EMAIL"),
            admin_password=seed_setting("DEV_ADMIN_PASSWORD"),
            expect=expect,
            http=http,
            post_stream=post_stream,
            sql=sql,
            service=service,
        ),
        results.check,
    )

    # --- Phase 5: Insights, read back against the rows ------------------------------------
    insights_checks(
        InsightsContext(web=web, control_api=control_api, expect=expect, sql=sql),
        people,
        traffic,
        results.check,
    )

    # --- Phase 6: Tenax Lab ----------------------------------------------------------------
    staff = lab_checks(
        LabContext(
            web=web,
            control_api=control_api,
            gateway=gateway,
            dev_key=key,
            expect=expect,
            http=http,
            sql=sql,
            stored_anywhere=stored_anywhere,
        ),
        people,
        results.check,
    )
    # --- Phase 8: adaptive quality optimisation ----------------------------------------------
    adaptive_checks(
        AdaptiveContext(
            web=web,
            control_api=control_api,
            gateway=gateway,
            dev_key=key,
            expect=expect,
            http=http,
            sql=sql,
            stored_anywhere=stored_anywhere,
        ),
        people,
        staff.get("dana"),
        results.check,
    )
    results.check("the official OpenAI SDK works against the gateway", official_sdk)

    # --- Phase 7: hardening ----------------------------------------------------------------
    def compose_output(*args: str) -> tuple[int, str]:
        result = compose(*args, capture=True)
        return result.returncode, result.stdout

    hardening_checks(
        HardeningContext(
            gateway=gateway,
            dev_key=key,
            expect=expect,
            http=http,
            sql=sql,
            compose=compose_output,
            environment=service_environment,
        ),
        results.check,
    )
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
