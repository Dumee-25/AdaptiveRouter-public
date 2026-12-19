"""The production-like staging stack on this machine (deploy/staging, ADR 0040).

    uv run scripts/tasks.py staging init       # make the secrets (once)
    uv run scripts/tasks.py staging up         # build, start, wait until healthy
    uv run scripts/tasks.py staging check      # prove it behaves like production
    uv run scripts/tasks.py staging retention  # the daily retention job, applied
    uv run scripts/tasks.py staging down [--volumes]

Standard library only. ``check`` creates an operator account with the account CLI, sets up
an organization through the control API (inside the private network, where the console
would call it), and then exercises the stack from outside only through the TLS proxy, as
a pilot customer would. Every value it generates stays in memory or in the git-ignored
secrets directory; none is printed.
"""

from __future__ import annotations

import contextlib
import http.cookiejar
import json
import os
import secrets
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
STAGING = ROOT / "deploy" / "staging"
SECRETS = STAGING / "secrets"
COMPOSE_FILE = STAGING / "compose.yml"
CONSOLE = "https://localhost:18443"
GATEWAY = "https://localhost:18444"
CA_FILE = SECRETS / "caddy-root.crt"
KEY_ID = "s1"
LONG_RUNNING = (
    "caddy",
    "postgres",
    "redis",
    "mock-llm",
    "gateway",
    "control-api",
    "lab-worker",
    "web",
)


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
    *args: str,
    capture: bool = False,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    command = [_docker(), "compose", "-f", str(COMPOSE_FILE), *args]
    if not capture:
        print(f"$ docker compose -f deploy/staging/compose.yml {' '.join(args)}", flush=True)
    result = subprocess.run(
        command,
        cwd=ROOT,
        input=stdin,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        env={**os.environ, **(env or {})},
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or "").strip()[-2000:] if capture else ""
        raise CheckFailed(f"docker compose {args[0]} failed ({result.returncode}) {detail}")
    return result


# --- init ------------------------------------------------------------------------------------

KEYGEN = """
import json
from tenax_security.vault import encode_key, generate_keypair
out = {}
for name in ("credential", "lab_data"):
    private, public = generate_keypair()
    out[name] = {"private": encode_key(private), "public": encode_key(public)}
print(json.dumps(out))
"""


def _write_secret(name: str, value: str) -> None:
    path = SECRETS / name
    path.write_bytes(value.encode("utf-8"))  # no newline, no translation
    with contextlib.suppress(OSError):  # Windows keeps its own ACLs
        path.chmod(0o600)


def init(*, force: bool = False) -> bool:
    """Generate every secret the stack needs. Refuses to overwrite unless forced."""
    if (SECRETS / "postgres_password").exists() and not force:
        print("deploy/staging/secrets already exists; use --force to replace it")
        print("(replacing it makes the existing staging database unreadable: run down --volumes)")
        return True
    SECRETS.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("error: 'uv' not found on PATH. Install uv: https://docs.astral.sh/uv/")
    generated = subprocess.run(
        [uv, "run", "--frozen", "--project", "packages/tenax_security", "python", "-c", KEYGEN],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if generated.returncode != 0:
        print(generated.stderr)
        return False
    keys = json.loads(generated.stdout)

    def token() -> str:
        return secrets.token_urlsafe(32)

    postgres_password, gateway_password, redis_password = token(), token(), token()
    values = {
        "postgres_password": postgres_password,
        "owner_database_url": f"postgresql+psycopg://tenax:{postgres_password}@postgres:5432/tenax",
        "gateway_database_password": gateway_password,
        "gateway_database_url": (
            f"postgresql+psycopg://tenax_gateway:{gateway_password}@postgres:5432/tenax"
        ),
        "redis_password": redis_password,
        "redis_url": f"redis://:{redis_password}@redis:6379/0",
        "internal_api_token": token(),
        "credential_public_keys": json.dumps({KEY_ID: keys["credential"]["public"]}),
        "credential_private_keys": json.dumps({KEY_ID: keys["credential"]["private"]}),
        "lab_data_public_keys": json.dumps({KEY_ID: keys["lab_data"]["public"]}),
        "lab_data_private_keys": json.dumps({KEY_ID: keys["lab_data"]["private"]}),
        "mock_provider_key": f"staging-mock-{token()}",
    }
    for name, value in values.items():
        _write_secret(name, value)
    print(f"wrote {len(values)} secrets to deploy/staging/secrets/ (git-ignored)")
    return True


# --- up / down -------------------------------------------------------------------------------


def up() -> bool:
    if not (SECRETS / "postgres_password").exists():
        print("no secrets yet: run `tasks.py staging init` first")
        return False
    ok = compose("up", "-d", "--build", "--wait", "--wait-timeout", "420", check=False)
    if ok.returncode == 0:
        print("\nStaging is up (TLS from a local certificate authority):")
        print(f"  console  {CONSOLE}")
        print(f"  gateway  {GATEWAY}/v1")
        print("Create the first account: see docs/operations/onboarding.md")
    return ok.returncode == 0


def down(*, volumes: bool) -> bool:
    extra = ["--volumes"] if volumes else []
    return (
        compose("--profile", "jobs", "down", "--remove-orphans", *extra, check=False).returncode
        == 0
    )


def retention(*, apply: bool = True) -> bool:
    args = [] if apply else ["python", "-m", "app.retention"]
    return (
        compose("--profile", "jobs", "run", "--rm", "retention", *args, check=False).returncode == 0
    )


# --- check -----------------------------------------------------------------------------------


def _tls_context() -> ssl.SSLContext:
    """Verify the proxy's certificate against Caddy's own root, never skip verification.

    Copied from the running proxy on every check: `down --volumes` deletes Caddy's local
    authority, and the next `up` creates a new one.
    """
    compose("cp", "caddy:/data/caddy/pki/authorities/local/root.crt", str(CA_FILE), capture=True)
    return ssl.create_default_context(cafile=str(CA_FILE))


class Client:
    def __init__(self, context: ssl.SSLContext) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(self.jar),
            _NoRedirect(),
        )

    def call(
        self,
        method: str,
        url: str,
        *,
        body: object = None,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
    ) -> tuple[int, dict[str, str], str]:
        data: bytes | None = None
        sent = dict(headers or {})
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            sent["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        # Only the fixed https:// addresses above are opened.
        request = urllib.request.Request(url, data=data, method=method, headers=sent)  # noqa: S310
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.status, _lower(response.headers), response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, _lower(error.headers), error.read().decode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _lower(headers: Any) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items()}


TENANT_SETUP = Path(__file__).with_name("staging_tenant.py")

# Run inside the gateway container: the private listener answers what the public refuses.
INTERNAL_PROBE = r"""
import urllib.request
with urllib.request.urlopen("http://127.0.0.1:9090/metrics", timeout=5) as response:
    text = response.read().decode()
print(text)
"""


def _secret(name: str) -> str:
    return (SECRETS / name).read_text(encoding="utf-8").strip()


def check() -> bool:
    results: list[tuple[str, bool, str]] = []
    world: dict[str, Any] = {"suffix": time.strftime("%Y%m%d%H%M%S")}

    def step(name: str, func: Callable[[], None]) -> None:
        try:
            func()
        except (CheckFailed, OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
            results.append((name, False, str(exc)[:500]))
            print(f"FAIL  {name}: {str(exc)[:500]}", flush=True)
        else:
            results.append((name, True, ""))
            print(f"ok    {name}", flush=True)

    def only_the_proxy_is_published() -> None:
        listed = compose("ps", "--format", "json", capture=True).stdout
        rows = [json.loads(line) for line in listed.splitlines() if line.strip()]
        by_service = {row["Service"]: row for row in rows}
        for service in LONG_RUNNING:
            expect(service in by_service, f"{service} is not running")
            expect(
                by_service[service].get("Health") == "healthy",
                (service, by_service[service].get("Health")),
            )
        for service, row in by_service.items():
            published = [p for p in row.get("Publishers") or [] if p.get("PublishedPort")]
            if service == "caddy":
                expect({p["PublishedPort"] for p in published} == {18443, 18444}, published)
                expect(all(p["URL"] == "127.0.0.1" for p in published), published)
            else:
                expect(not published, f"{service} publishes {published}")
        expect(not _secret_in_environment(), "a secret is in a container's environment")

    def tls_and_headers() -> None:
        context = _tls_context()
        world["client"] = Client(context)
        client: Client = world["client"]
        status, headers, _ = client.call("GET", f"{CONSOLE}/healthz")
        expect(status == 200, status)
        expect("max-age=31536000" in headers.get("strict-transport-security", ""), headers)
        expect("server" not in headers, headers)
        csp = headers.get("content-security-policy", "")
        expect("default-src 'self'" in csp and "frame-ancestors 'none'" in csp, csp)
        status, _, _ = client.call("GET", f"{GATEWAY}/health/ready")
        expect(status == 200, status)
        # Without the staging CA, the certificate is not trusted: verification is real.
        try:
            urllib.request.urlopen(f"{CONSOLE}/healthz", timeout=10)  # noqa: S310
        except urllib.error.URLError as error:
            expect("CERTIFICATE_VERIFY_FAILED" in str(error.reason), error.reason)
        else:
            raise CheckFailed("the certificate verified without the staging CA")
        # Plain HTTP on the TLS port is refused, not served.
        status, _, _ = _plain_http("http://localhost:18443/healthz")
        expect(status != 200, status)

    def private_paths_stay_private() -> None:
        client: Client = world["client"]
        for path in ("/metrics", "/internal/v1/probe", "/docs", "/redoc"):
            status, _, _ = client.call("GET", f"{GATEWAY}{path}")
            expect(status == 404, (path, status))
        # The machine-readable contract is public on purpose; it lists no private route.
        status, _, document = client.call("GET", f"{GATEWAY}/openapi.json")
        expect(status == 200, ("/openapi.json", status))
        paths = set(json.loads(document)["paths"])
        expect(paths and not any(p.startswith(("/internal", "/metrics")) for p in paths), paths)
        result = compose("exec", "-T", "redis", "redis-cli", "ping", capture=True, check=False)
        expect("NOAUTH" in (result.stdout + result.stderr), "Redis answered without a password")

    def operator_creates_an_account() -> None:
        world["email"] = f"operator-{world['suffix']}@staging.local"
        world["password"] = secrets.token_urlsafe(24)
        compose(
            "exec",
            "-T",
            "control-api",
            "python",
            "-m",
            "app.admin_cli",
            "create-user",
            world["email"],
            "--password-stdin",
            "--actor",
            "staging-check",
            capture=True,
            stdin=world["password"] + "\n",
        )

    def sign_in_through_the_console() -> None:
        person = Client(_tls_context())
        form = {"email": world["email"], "password": world["password"], "next": "/console"}
        status, headers, _ = person.call(
            "POST", f"{CONSOLE}/auth/login", form=form, headers={"Origin": CONSOLE}
        )
        expect(
            status == 303 and headers.get("location") == "/console",
            (status, headers.get("location")),
        )
        cookie = headers.get("set-cookie", "")
        expect(
            "tenax_session=" in cookie and "secure" in cookie.lower(), "no Secure session cookie"
        )
        status, _, page = person.call("GET", f"{CONSOLE}/console/welcome")
        expect(status == 200 and "Create your organization" in page, status)
        status, _, _ = person.call(
            "POST", f"{CONSOLE}/auth/login", form=form, headers={"Origin": "https://evil.example"}
        )
        expect(status == 403, f"a cross-site sign-in got {status}")

    def an_organization_is_set_up() -> None:
        result = compose(
            "exec",
            "-T",
            "-e",
            "CHECK_EMAIL",
            "-e",
            "CHECK_PASSWORD",
            "-e",
            "CHECK_MOCK_KEY",
            "-e",
            "CHECK_SUFFIX",
            "control-api",
            "python",
            "-",
            capture=True,
            stdin=TENANT_SETUP.read_text(encoding="utf-8"),
            env={
                "CHECK_EMAIL": world["email"],
                "CHECK_PASSWORD": world["password"],
                "CHECK_MOCK_KEY": _secret("mock_provider_key"),
                "CHECK_SUFFIX": world["suffix"],
            },
        )
        out = json.loads(result.stdout.strip().splitlines()[-1])
        expect(out["verification"] == "active", f"provider verification: {out['verification']}")
        world["key"] = out["key"]

    def the_gateway_serves_over_tls() -> None:
        client: Client = world["client"]
        auth = {"Authorization": f"Bearer {world['key']}"}
        body = {"model": "tenax/auto", "messages": [{"role": "user", "content": "Say hello."}]}
        status, headers, text = client.call(
            "POST", f"{GATEWAY}/v1/chat/completions", body=body, headers=auth
        )
        expect(status == 200, (status, text[:300]))
        expect("x-tenax-route-id" in headers, headers)
        expect("x-tenax-provider" not in headers, "staging exposes the chosen deployment")
        expect(json.loads(text)["choices"][0]["message"]["content"], text[:200])
        status, _, streamed = client.call(
            "POST", f"{GATEWAY}/v1/chat/completions", body={**body, "stream": True}, headers=auth
        )
        expect(status == 200 and streamed.rstrip().endswith("data: [DONE]"), streamed[-200:])
        status, _, _ = client.call(
            "POST",
            f"{GATEWAY}/v1/chat/completions",
            body=body,
            headers={"Authorization": "Bearer tx_live_nope"},
        )
        expect(status == 401, status)

    def the_gateway_role_is_limited() -> None:
        env = {"PGPASSWORD": _secret("gateway_database_password")}
        base = [
            "exec",
            "-T",
            "-e",
            "PGPASSWORD",
            "postgres",
            "psql",
            "-h",
            "127.0.0.1",
            "-U",
            "tenax_gateway",
            "-d",
            "tenax",
            "-tAc",
        ]
        allowed = compose(*base, "SELECT count(*) FROM deployments", capture=True, env=env)
        expect(allowed.stdout.strip().isdigit(), allowed.stdout)
        for table in ("users", "sessions", "audit_events", "evaluation_items"):
            denied = compose(
                *base,
                f"SELECT 1 FROM {table} LIMIT 1",  # noqa: S608 - fixed table names
                capture=True,
                env=env,
                check=False,
            )
            expect(
                denied.returncode != 0 and "permission denied" in denied.stderr,
                (table, denied.stderr),
            )
        removed = compose(
            *base, "DELETE FROM routing_decisions", capture=True, env=env, check=False
        )
        expect("permission denied" in removed.stderr, removed.stderr)

    def metrics_on_the_private_listener() -> None:
        result = compose("exec", "-T", "gateway", "python", "-", capture=True, stdin=INTERNAL_PROBE)
        expect('tenax_requests_total{status="ok"' in result.stdout, "no served request counted")
        expect("tenax_gateway_overhead_seconds_bucket" in result.stdout, "no overhead histogram")

    def retention_runs() -> None:
        result = compose(
            "--profile",
            "jobs",
            "run",
            "--rm",
            "retention",
            "python",
            "-m",
            "app.retention",
            capture=True,
        )
        expect("dry run" in result.stdout, result.stdout[-300:])

    step(
        "only the TLS proxy is published, everything healthy, no secret in an environment",
        only_the_proxy_is_published,
    )
    step("TLS with a verified chain, HSTS and the console's security headers", tls_and_headers)
    step(
        "metrics, internal routes, API docs and Redis are not reachable from outside",
        private_paths_stay_private,
    )
    step("an operator creates the first account with the account CLI", operator_creates_an_account)
    step(
        "the account signs in through the console over HTTPS, with a Secure cookie",
        sign_in_through_the_console,
    )
    step(
        "an organization connects the mock upstream, verified by the gateway",
        an_organization_is_set_up,
    )
    step(
        "the gateway serves, streams and refuses over TLS, without route details",
        the_gateway_serves_over_tls,
    )
    step(
        "the gateway's database role cannot read people, sessions or audit, or delete",
        the_gateway_role_is_limited,
    )
    step("metrics are served on the gateway's private listener", metrics_on_the_private_listener)
    step("the retention job runs (dry run)", retention_runs)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\nstaging check: {len(results) - len(failed)} of {len(results)} passed")
    return not failed


def _plain_http(url: str) -> tuple[int, dict[str, str], str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310
            return response.status, _lower(response.headers), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, _lower(error.headers), ""
    except (urllib.error.URLError, OSError):
        return 0, {}, ""


def _secret_in_environment() -> bool:
    """True if any generated secret appears in any container's configured environment."""
    values = [
        _secret(name)
        for name in (
            "postgres_password",
            "gateway_database_password",
            "redis_password",
            "internal_api_token",
            "mock_provider_key",
        )
    ]
    values.append(json.loads(_secret("credential_private_keys"))[KEY_ID])
    values.append(json.loads(_secret("lab_data_private_keys"))[KEY_ID])
    ids = compose("ps", "-q", capture=True).stdout.split()
    inspected = subprocess.run(
        [_docker(), "inspect", *ids], capture_output=True, text=True, encoding="utf-8", check=False
    ).stdout
    configured = json.dumps([item["Config"]["Env"] for item in json.loads(inspected)])
    return any(value in configured for value in values)
