"""Phase 3 smoke checks: Connect, multitenancy and the console, against the real stack.

Two people who have never met each set up their own organization, and the checks
prove the done-when of SPEC.md section 19, Phase 3: each configures credentials
and makes routed calls, nobody reaches anyone else's data, and a credential is
never returned as plaintext.

The second organization is made through the same doors a person would use: the
web server's sign-up form, then the control API (where changes are made; the
console's own forms are Server Actions, which a plain HTTP client cannot call),
and the gateway with the key it was given. The web console is then read as each
person to see what it shows them. Standard library only.

``smoke.py`` calls ``connect_checks`` and supplies what it already has (a way to
call HTTP, a way to run SQL); this module holds the Phase 3 specifics.
"""

from __future__ import annotations

import http.cookiejar
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Expect = Callable[[object, object], None]
HttpCall = Callable[..., tuple[int, dict[str, str], Any]]
SqlCall = Callable[..., str]
Register = Callable[[str, Callable[[], None]], None]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand 3xx back to the caller: the checks look at the redirect itself."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Person:
    """One signed-in person: a cookie jar, and the CSRF token the control API wants."""

    def __init__(self, email: str, password: str) -> None:
        self.email = email
        self.password = password
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect()
        )
        self.csrf: str | None = None
        self.user_id: str | None = None

    def call(
        self,
        method: str,
        url: str,
        *,
        json_body: object | None = None,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        data: bytes | None = None
        sent = dict(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode()
            sent["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form).encode()
            sent["Content-Type"] = "application/x-www-form-urlencoded"
        if self.csrf and method not in ("GET", "HEAD") and "/api/v1/" in url:
            sent.setdefault("x-csrf-token", self.csrf)
        request = urllib.request.Request(url, data=data, method=method, headers=sent)  # noqa: S310
        try:
            with self.opener.open(request, timeout=60) as response:
                status, raw_headers, raw = response.status, response.headers, response.read()
        except urllib.error.HTTPError as err:
            status, raw_headers, raw = err.code, err.headers, err.read()
        return (
            status,
            {key.lower(): value for key, value in raw_headers.items()},
            raw.decode("utf-8", errors="replace"),
        )

    def api(self, method: str, url: str, body: object | None = None) -> tuple[int, Any]:
        status, _, text = self.call(method, url, json_body=body)
        try:
            return status, json.loads(text) if text else None
        except json.JSONDecodeError:
            return status, text

    def set_cookie_headers(self, response_headers: dict[str, str]) -> str:
        return response_headers.get("set-cookie", "")


# The gateway keeps each project's catalog this long (CATALOG_CACHE_SECONDS, ADR 0043). A
# check that changes the catalog in the database waits it out before the gateway can see it.
CATALOG_CACHE_SECONDS = 2.0


def wait_for_the_catalog() -> None:
    time.sleep(CATALOG_CACHE_SECONDS + 0.5)


@dataclass
class World:
    """Everything the checks pass between them, filled in by the setup check."""

    suffix: str = field(default_factory=lambda: secrets.token_hex(3))
    alice: Person | None = None
    bob: Person | None = None
    carol: Person | None = None
    alice_web: Person | None = None
    bob_web: Person | None = None
    carol_web: Person | None = None
    ids: dict[str, str] = field(default_factory=dict)
    bob_key: str = ""
    throwaway: str = ""  # a credential that is stored, then destroyed
    seen: list[str] = field(default_factory=list)  # every response body, for the secret scan


@dataclass(frozen=True)
class Context:
    web: str
    control_api: str
    gateway: str
    mock: str
    alice_virtual_key: str
    admin_email: str
    admin_password: str
    first_provider_key: str
    second_provider_key: str
    expect: Expect
    http: HttpCall
    sql: SqlCall
    fingerprint: Callable[[str], str]


PASSWORD = "a long enough passphrase for tests"  # noqa: S105 - a throwaway test account
SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
}


def _text_of(html: str) -> str:
    html = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    html = re.sub(r"<template.*?</template>", "", html, flags=re.S)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", html)


def connect_checks(ctx: Context, register: Register) -> World:
    """Run the Phase 3 checks; return the people and ids they set up, for later phases."""
    world = World()
    expect = ctx.expect

    def need(person: Person | None) -> Person:
        expect(person is not None, "an earlier setup step did not run")
        if person is None:  # expect() has already raised; this narrows the type
            raise RuntimeError("unreachable")
        return person

    def keep(*bodies: object) -> None:
        for body in bodies:
            world.seen.append(body if isinstance(body, str) else json.dumps(body))

    # --- the web console's front door --------------------------------------------------

    def console_needs_sign_in() -> None:
        visitor = Person("nobody@example.test", "x")
        status, headers, _ = visitor.call("GET", f"{ctx.web}/console/providers")
        expect(status == 307, (status, headers))
        expect(headers["location"].startswith("/login?next="), headers)
        expect("%2Fconsole%2Fproviders" in headers["location"], headers)
        status, _, page = visitor.call("GET", f"{ctx.web}/login")
        expect(status == 200 and "Sign in" in page, status)
        for name, value in SECURITY_HEADERS.items():
            expect(headers.get(name) == value, (name, headers))
        expect("frame-ancestors 'none'" in headers.get("content-security-policy", ""), headers)

    def sign_in_resists_forgery_and_guessing() -> None:
        visitor = Person("admin@x.test", "x")
        form = {"email": ctx.admin_email, "password": ctx.admin_password, "next": "/console"}
        # another site's form post does nothing at all
        status, _, _ = visitor.call(
            "POST", f"{ctx.web}/auth/login", form=form, headers={"Origin": "http://evil.example"}
        )
        expect(status == 403, status)
        expect(not list(visitor.jar), "a cross-site post set a cookie")
        # a wrong password is a redirect back, with no session and nothing reflected
        status, headers, _ = visitor.call(
            "POST",
            f"{ctx.web}/auth/login",
            form={**form, "password": "definitely not it"},
            headers={"Origin": ctx.web},
        )
        expect(status == 303, status)
        expect(headers["location"].startswith("/login?error=invalid"), headers)
        expect(ctx.admin_email not in headers["location"], "the e-mail was put in the URL")
        expect("set-cookie" not in headers, headers)
        # a link cannot choose where you land
        status, headers, _ = visitor.call(
            "POST",
            f"{ctx.web}/auth/login",
            form={**form, "next": "https://evil.example/"},
            headers={"Origin": ctx.web},
        )
        expect(status == 303 and headers["location"] == "/console", headers)

    def sign_in_starts_a_session() -> None:
        person = Person(ctx.admin_email, ctx.admin_password)
        status, headers, _ = person.call(
            "POST",
            f"{ctx.web}/auth/login",
            form={"email": ctx.admin_email, "password": ctx.admin_password, "next": "/console"},
            headers={"Origin": ctx.web},
        )
        expect(status == 303 and headers["location"] == "/console", (status, headers))
        cookie = headers.get("set-cookie", "")
        expect("tenax_session=" in cookie, cookie)
        expect("httponly" in cookie.lower() and "samesite=lax" in cookie.lower(), cookie)
        world.alice_web = person
        status, headers, page = person.call("GET", f"{ctx.web}/console")
        expect(status == 200, status)
        expect(headers.get("cache-control") == "no-store", headers)
        expect("Overview" in page, "no console")
        token = re.search(r"tenax_session=([^;]+)", cookie)
        expect(token is not None, cookie)
        if token is None:
            raise RuntimeError("unreachable")
        keep(page)
        expect(token.group(1) not in page, "the session token was put in a page")

    # --- a second organization, set up by a second person ----------------------------------

    def a_second_person_sets_up_their_own_organization() -> None:
        email = f"bob-{world.suffix}@smoke.test"
        bob_web = Person(email, PASSWORD)
        status, headers, _ = bob_web.call(
            "POST",
            f"{ctx.web}/auth/signup",
            form={"email": email, "password": PASSWORD, "display_name": "Bob"},
            headers={"Origin": ctx.web},
        )
        expect(status == 303 and headers["location"] == "/console", (status, headers))
        expect("tenax_session=" in headers.get("set-cookie", ""), headers)
        world.bob_web = bob_web

        bob = Person(email, PASSWORD)
        status, body = bob.api(
            "POST", f"{ctx.control_api}/api/v1/auth/login", {"email": email, "password": PASSWORD}
        )
        expect(status == 200, (status, body))
        bob.csrf = body["csrf_token"]
        world.bob = bob

        status, org = bob.api(
            "POST", f"{ctx.control_api}/api/v1/organizations", {"name": f"Bob Org {world.suffix}"}
        )
        expect(status == 201, (status, org))
        status, project = bob.api(
            "POST",
            f"{ctx.control_api}/api/v1/projects",
            {"organization_id": org["id"], "name": "bob-app", "environment": "development"},
        )
        expect(status == 201, (status, project))
        world.ids.update(bob_org=org["id"], bob_project=project["id"])

        # Alice's side, as the control API sees it
        alice = Person(ctx.admin_email, ctx.admin_password)
        status, body = alice.api(
            "POST",
            f"{ctx.control_api}/api/v1/auth/login",
            {"email": ctx.admin_email, "password": ctx.admin_password},
        )
        expect(status == 200, (status, body))
        alice.csrf = body["csrf_token"]
        world.alice = alice
        status, me = alice.api("GET", f"{ctx.control_api}/api/v1/me")
        expect(status == 200 and me["memberships"], (status, me))
        alice_org = me["memberships"][0]["organization_id"]
        status, projects = alice.api(
            "GET", f"{ctx.control_api}/api/v1/projects?organization_id={alice_org}"
        )
        status_p, providers = alice.api(
            "GET", f"{ctx.control_api}/api/v1/providers?organization_id={alice_org}"
        )
        status_d, deployments = alice.api(
            "GET", f"{ctx.control_api}/api/v1/deployments?organization_id={alice_org}&limit=100"
        )
        expect(status == status_p == status_d == 200, (status, status_p, status_d))
        world.ids.update(
            alice_org=alice_org,
            alice_project=projects["data"][0]["id"],
            alice_provider=next(p["id"] for p in providers["data"] if p["name"] == "mock-llm"),
            alice_deployment=next(d["id"] for d in deployments["data"] if d["name"] == "mock-fast"),
        )

    def the_second_organization_verifies_its_provider_through_the_gateway() -> None:
        bob = need(world.bob)
        org = world.ids["bob_org"]
        status, provider = bob.api(
            "POST",
            f"{ctx.control_api}/api/v1/providers",
            {
                "organization_id": org,
                "name": "bob-mock",
                "vendor": "mock",
                "base_url": "http://mock-llm:8090",
                "secret": ctx.second_provider_key,
            },
        )
        expect(status == 201, (status, provider))
        expect(provider["status"] == "pending" and provider["has_credential"], provider)
        expect(ctx.second_provider_key not in json.dumps(provider), "the credential came back")
        keep(provider)
        world.ids["bob_provider"] = provider["id"]

        status, verdict = bob.api(
            "POST", f"{ctx.control_api}/api/v1/providers/{provider['id']}/test"
        )
        expect(status == 200 and verdict["ok"] is True, (status, verdict))
        status, provider = bob.api("GET", f"{ctx.control_api}/api/v1/providers/{provider['id']}")
        expect(provider["status"] == "active" and provider["last_verified_at"], provider)
        keep(provider)

        # a wrong credential is a failed verification with a code, not an error page
        status, bad = bob.api(
            "POST",
            f"{ctx.control_api}/api/v1/providers",
            {
                "organization_id": org,
                "name": "bob-wrong-key",
                "vendor": "mock",
                "base_url": "http://mock-llm:8090",
                "secret": "not-a-key-the-mock-accepts",
            },
        )
        expect(status == 201, (status, bad))
        status, verdict = bob.api("POST", f"{ctx.control_api}/api/v1/providers/{bad['id']}/test")
        expect(
            verdict["ok"] is False and verdict["error_code"] == "UPSTREAM_REJECTED_CREDENTIAL",
            verdict,
        )
        status, after = bob.api("GET", f"{ctx.control_api}/api/v1/providers/{bad['id']}")
        expect(after["status"] == "failed", after)
        expect("not-a-key-the-mock-accepts" not in json.dumps(after), "the credential came back")
        # a host the operator has not approved is refused when it is saved
        status, refused = bob.api(
            "POST",
            f"{ctx.control_api}/api/v1/providers",
            {
                "organization_id": org,
                "name": "bob-internal",
                "vendor": "evil",
                "base_url": "http://169.254.169.254/latest",
            },
        )
        expect(status == 400, (status, refused))

    def the_second_organization_configures_a_model_and_routes_with_its_own_key() -> None:
        bob = need(world.bob)
        base = ctx.control_api
        project = world.ids["bob_project"]
        status, deployment = bob.api(
            "POST",
            f"{base}/api/v1/deployments",
            {
                "organization_id": world.ids["bob_org"],
                "provider_account_id": world.ids["bob_provider"],
                "name": "bob-model",
                "model_id": "mock-llm-1",
                "region": "eu-west",
                "region_verified": True,
                "capabilities": {"chat": True, "streaming": True, "stream_usage": True},
                "context_window": 8192,
                "max_output_tokens": 1024,
                "rate_card": {"input_per_million": "0.1", "output_per_million": "0.4"},
                "latency_prior": {"ttfb_ms": 200, "ms_per_output_token": "5"},
                "reliability_prior": 0.97,
            },
        )
        expect(status == 201, (status, deployment))
        world.ids["bob_deployment"] = deployment["id"]
        status, alias = bob.api(
            "PUT",
            f"{base}/api/v1/projects/{project}/aliases/bob-model",
            {"deployments": [{"deployment_id": deployment["id"]}]},
        )
        expect(status == 200, (status, alias))
        policy = {
            "schema_version": 1,
            "name": "bob-priority",
            "routing": {
                "strategy": "priority",
                "allowed_model_aliases": ["bob-model"],
                "priority_order": ["bob-model"],
                "output_token_estimate": {
                    "source": "rolling_average",
                    "min_samples": 5,
                    "default_output_tokens": 100,
                    "max_output_tokens_bound": 512,
                },
            },
            "constraints": {
                "max_estimated_request_cost_usd": "1.00",
                "deadline_ms": 25000,
                "unknown_price_behavior": "reject",
                "quality_gates": [],
            },
            "reliability": {
                "max_total_attempts": 1,
                "retry_transient_statuses": [],
                "fallback_before_first_byte": False,
                "fallback_after_first_byte": False,
                "timeout_connect_ms": 3000,
                "timeout_first_byte_ms": 12000,
            },
        }
        status, published = bob.api(
            "POST", f"{base}/api/v1/projects/{project}/policies", {"document": policy}
        )
        expect(status == 201 and published["version"] == 1, (status, published))
        status, _ = bob.api(
            "POST", f"{base}/api/v1/projects/{project}/policies/bob-priority/versions/1/activate"
        )
        expect(status == 200, status)
        status, _ = bob.api(
            "PUT", f"{base}/api/v1/projects/{project}/default-policy", {"policy": "bob-priority"}
        )
        expect(status == 200, status)

        status, key = bob.api(
            "POST",
            f"{base}/api/v1/projects/{project}/keys",
            {"name": "smoke", "scopes": ["inference"]},
        )
        expect(status == 201 and key["secret"].startswith("tx_test_"), (status, key))
        world.bob_key = key["secret"]
        status, listing = bob.api("GET", f"{base}/api/v1/projects/{project}/keys")
        expect(world.bob_key not in json.dumps(listing), "the key was listed in the clear")
        keep(listing)

        http_get = ctx.http
        http_get("POST", f"{ctx.mock}/_mock/reset")
        auth = {"Authorization": f"Bearer {world.bob_key}"}
        for model in ("tenax/auto", "bob-model"):
            status, headers, body = ctx.http(
                "POST",
                f"{ctx.gateway}/v1/chat/completions",
                {"model": model, "messages": [{"role": "user", "content": "Say hello."}]},
                auth,
            )
            expect(status == 200, (model, status, body))
            expect(headers["x-tenax-model"] == "bob-model", headers)
        seen = http_get("GET", f"{ctx.mock}/_mock/credentials")[2]
        expect(set(seen) == {ctx.fingerprint(ctx.second_provider_key)}, seen)  # only Bob's

    def each_organization_uses_its_own_credential() -> None:
        ctx.http("POST", f"{ctx.mock}/_mock/reset")
        status, _, body = ctx.http(
            "POST",
            f"{ctx.gateway}/v1/chat/completions",
            {"model": "mock-fast", "messages": [{"role": "user", "content": "Say hello."}]},
            {"Authorization": f"Bearer {ctx.alice_virtual_key}"},
        )
        expect(status == 200, (status, body))
        seen = ctx.http("GET", f"{ctx.mock}/_mock/credentials")[2]
        expect(set(seen) == {ctx.fingerprint(ctx.first_provider_key)}, seen)  # only Alice's

    def neither_can_route_to_the_others_models() -> None:
        def ask(key: str, model: str) -> tuple[int, Any]:
            status, _, body = ctx.http(
                "POST",
                f"{ctx.gateway}/v1/chat/completions",
                {"model": model, "messages": [{"role": "user", "content": "Say hello."}]},
                {"Authorization": f"Bearer {key}"},
            )
            return status, body

        for key, model in ((world.bob_key, "mock-fast"), (ctx.alice_virtual_key, "bob-model")):
            status, body = ask(key, model)
            expect(
                status == 404 and body["error"]["code"] == "UNKNOWN_MODEL_ALIAS",
                (model, status, body),
            )
        for key, own, other in (
            (world.bob_key, "bob-model", "mock-fast"),
            (ctx.alice_virtual_key, "mock-fast", "bob-model"),
        ):
            status, _, listing = ctx.http(
                "GET", f"{ctx.gateway}/v1/models", None, {"Authorization": f"Bearer {key}"}
            )
            ids = {m["id"] for m in listing["data"]}
            expect(status == 200 and own in ids and other not in ids, (own, sorted(ids)))

    def neither_can_reach_the_others_resources_in_the_control_api() -> None:
        bob, alice, ids, base = need(world.bob), need(world.alice), world.ids, ctx.control_api

        def refused(person: Person, method: str, path: str, body: object | None = None) -> None:
            status, answer = person.api(method, f"{base}{path}", body)
            expect(status == 404, (person.email, method, path, status, answer))
            expect(answer["error"]["code"] == "NOT_FOUND", answer)

        for path, method, body in (
            (f"/api/v1/providers/{ids['alice_provider']}", "GET", None),
            (f"/api/v1/providers/{ids['alice_provider']}", "PATCH", {"name": "stolen"}),
            (f"/api/v1/providers/{ids['alice_provider']}/test", "POST", None),
            (
                f"/api/v1/providers/{ids['alice_provider']}/rotate-credential",
                "POST",
                {"secret": "x"},
            ),
            (f"/api/v1/providers/{ids['alice_provider']}", "DELETE", None),
            (f"/api/v1/deployments/{ids['alice_deployment']}", "GET", None),
            (f"/api/v1/deployments/{ids['alice_deployment']}", "PATCH", {"enabled": False}),
            (f"/api/v1/projects/{ids['alice_project']}/keys", "GET", None),
            (f"/api/v1/projects/{ids['alice_project']}/keys", "POST", {"name": "x"}),
            (f"/api/v1/projects/{ids['alice_project']}/policies", "GET", None),
            (f"/api/v1/projects/{ids['alice_project']}/aliases", "GET", None),
            (f"/api/v1/organizations/{ids['alice_org']}/members", "GET", None),
            (f"/api/v1/organizations/{ids['alice_org']}/audit-events", "GET", None),
        ):
            refused(bob, method, path, body)
        for path, method, body in (
            (f"/api/v1/providers/{ids['bob_provider']}", "GET", None),
            (f"/api/v1/providers/{ids['bob_provider']}/test", "POST", None),
            (f"/api/v1/deployments/{ids['bob_deployment']}", "GET", None),
            (f"/api/v1/projects/{ids['bob_project']}/keys", "GET", None),
            (f"/api/v1/organizations/{ids['bob_org']}/members", "GET", None),
        ):
            refused(alice, method, path, body)
        # Bob's alias cannot be pointed at Alice's deployment; a list for her organization is empty
        refused(
            bob,
            "PUT",
            f"/api/v1/projects/{ids['bob_project']}/aliases/steal",
            {"deployments": [{"deployment_id": ids["alice_deployment"]}]},
        )
        for kind in ("providers", "deployments"):
            status, listing = bob.api(
                "GET", f"{base}/api/v1/{kind}?organization_id={ids['alice_org']}"
            )
            expect(status == 200 and listing["data"] == [], (kind, status, listing))

    # --- what each person is shown in the console -------------------------------------------

    def each_console_shows_only_its_own_organization() -> None:
        bob_web, alice_web = need(world.bob_web), need(world.alice_web)
        pages = {}
        for who, person in (("alice", alice_web), ("bob", bob_web)):
            for path in ("providers", "deployments", "keys", "policies", "audit", "team"):
                status, _, html = person.call("GET", f"{ctx.web}/console/{path}")
                expect(status == 200, (who, path, status))
                pages[(who, path)] = _text_of(html)
                keep(html)
        # Bob has no organization-wide data of Alice's anywhere in what he is shown
        for path in ("providers", "deployments", "keys", "policies", "audit", "team"):
            text = pages[("bob", path)]
            for foreign in (
                "local-ollama",
                "mock-fast",
                "mock-economy",
                "Tenax Dev Organization",
                ctx.admin_email,
            ):
                expect(foreign not in text, (path, foreign))
            text = pages[("alice", path)]
            for foreign in ("bob-mock", "bob-model", "bob-priority", f"Bob Org {world.suffix}"):
                expect(foreign not in text, ("alice", path, foreign))
        expect("bob-mock" in pages[("bob", "providers")], "Bob's provider is not listed")
        expect("bob-model" in pages[("bob", "deployments")], "Bob's deployment is not listed")
        expect("bob-priority" in pages[("bob", "policies")], "Bob's policy is not listed")
        expect("mock-llm" in pages[("alice", "providers")], "Alice's provider is not listed")
        expect(
            "provider.created" in pages[("bob", "audit")], "Bob's changes are not in his audit log"
        )

    def a_role_decides_what_a_member_can_do() -> None:
        bob, base = need(world.bob), ctx.control_api
        email = f"carol-{world.suffix}@smoke.test"
        carol_web = Person(email, PASSWORD)
        status, headers, _ = carol_web.call(
            "POST",
            f"{ctx.web}/auth/signup",
            form={"email": email, "password": PASSWORD},
            headers={"Origin": ctx.web},
        )
        expect(status == 303, (status, headers))
        world.carol_web = carol_web
        carol = Person(email, PASSWORD)
        status, body = carol.api(
            "POST", f"{base}/api/v1/auth/login", {"email": email, "password": PASSWORD}
        )
        expect(status == 200, (status, body))
        carol.csrf = body["csrf_token"]
        world.carol = carol

        status, member = bob.api(
            "POST",
            f"{base}/api/v1/organizations/{world.ids['bob_org']}/members",
            {"email": email, "role": "viewer"},
        )
        expect(status == 201 and member["role"] == "viewer", (status, member))

        status, me = carol.api("GET", f"{base}/api/v1/me")
        permissions = me["memberships"][0]["permissions"]
        expect(
            "keys.create" not in permissions and "providers.manage" not in permissions, permissions
        )
        expect("deployments.read" in permissions, permissions)
        # the API refuses what the role does not include...
        status, answer = carol.api(
            "POST", f"{base}/api/v1/projects/{world.ids['bob_project']}/keys", {"name": "nope"}
        )
        expect(status == 403 and answer["error"]["code"] == "FORBIDDEN", (status, answer))
        status, answer = carol.api(
            "POST",
            f"{base}/api/v1/providers",
            {
                "organization_id": world.ids["bob_org"],
                "name": "carol-provider",
                "vendor": "mock",
                "base_url": "http://mock-llm:8090",
            },
        )
        expect(status == 403, (status, answer))
        status, listing = carol.api(
            "GET", f"{base}/api/v1/providers?organization_id={world.ids['bob_org']}"
        )
        expect(status == 200 and listing["data"] == [], (status, listing))  # not hers to see
        # ...and the console does not offer it, or show it
        status, _, html = carol_web.call("GET", f"{ctx.web}/console")
        expect(status == 200, status)
        expect('href="/console/deployments"' in html, "a viewer should see deployments")
        for refused_link in ("/console/keys", "/console/audit", "/console/providers"):
            expect(f'href="{refused_link}"' not in html, f"the nav offers {refused_link}")
        status, _, html = carol_web.call("GET", f"{ctx.web}/console/providers")
        expect("Your role does not include this" in _text_of(html), "no permission notice")
        expect("bob-mock" not in _text_of(html), "a viewer saw a provider account")

    # --- credentials are never shown --------------------------------------------------------------

    def deleting_a_provider_destroys_its_credential() -> None:
        # Incident response (SPEC.md section 13.2): a stored credential can be destroyed. The
        # account cannot go while a deployment uses it, and every row that belongs to the
        # deployment goes first. Real foreign keys, so this needs the real database.
        bob = need(world.bob)
        base, org = ctx.control_api, world.ids["bob_org"]
        world.throwaway = f"throwaway-credential-{world.suffix}-0123456789"
        status, provider = bob.api(
            "POST",
            f"{base}/api/v1/providers",
            {
                "organization_id": org,
                "name": f"throwaway-{world.suffix}",
                "vendor": "mock",
                "base_url": "http://mock-llm:8090",
                "secret": world.throwaway,
            },
        )
        expect(status == 201, (status, provider))
        status, deployment = bob.api(
            "POST",
            f"{base}/api/v1/deployments",
            {
                "organization_id": org,
                "provider_account_id": provider["id"],
                "name": f"throwaway-model-{world.suffix}",
                "model_id": "mock-llm-1",
                "capabilities": {"chat": True},
                "context_window": 4096,
                "max_output_tokens": 512,
                "rate_card": {"input_per_million": "0.1", "output_per_million": "0.4"},
            },
        )
        expect(status == 201, (status, deployment))
        keep(provider, deployment)
        # verifying records a health sample, so the deployment has a row of every kind
        status, verdict = bob.api("POST", f"{base}/api/v1/providers/{provider['id']}/test")
        expect(status == 200, (status, verdict))

        belongs_to_it = {
            "the deployment": "SELECT count(*) FROM deployments WHERE id = :'v'",
            "its capability profile": "SELECT count(*) FROM capability_profiles "
            "WHERE deployment_id = :'v'",
            "its rate card": "SELECT count(*) FROM rate_cards WHERE deployment_id = :'v'",
            "its health sample": "SELECT count(*) FROM deployment_health "
            "WHERE deployment_id = :'v'",
        }
        for what, query in belongs_to_it.items():
            expect(ctx.sql(query, v=deployment["id"]) == "1", f"{what} was not stored")

        status, refused = bob.api("DELETE", f"{base}/api/v1/providers/{provider['id']}")
        expect(status == 409, ("an account in use was deleted", status, refused))
        status, _ = bob.api("DELETE", f"{base}/api/v1/deployments/{deployment['id']}")
        expect(status == 204, status)
        status, _ = bob.api("DELETE", f"{base}/api/v1/providers/{provider['id']}")
        expect(status == 204, status)

        for what, query in belongs_to_it.items():
            expect(ctx.sql(query, v=deployment["id"]) == "0", f"{what} is still stored")
        stored = ctx.sql("SELECT count(*) FROM provider_accounts WHERE id = :'v'", v=provider["id"])
        expect(stored == "0", "the account, and its sealed credential, is still stored")
        status, _ = bob.api("GET", f"{base}/api/v1/deployments/{deployment['id']}")
        expect(status == 404, status)

        status, log = bob.api("GET", f"{base}/api/v1/organizations/{org}/audit-events?limit=100")
        expect(status == 200, status)
        events = {entry["event"] for entry in log["data"]}
        expect({"deployment.deleted", "provider.deleted"} <= events, events)
        keep(log)

    def credentials_are_sealed_and_never_shown() -> None:
        secrets_in_play = [
            secret
            for secret in (
                ctx.first_provider_key,
                ctx.second_provider_key,
                world.bob_key,
                world.throwaway,
            )
            if secret
        ]
        blob = "\n".join(world.seen)
        for secret in secrets_in_play:
            expect(secret not in blob, "a secret appeared in a response or page")
        # the audit log of each organization, which records these changes, holds none of them
        for person in (need(world.alice), need(world.bob)):
            org = world.ids["alice_org" if person is world.alice else "bob_org"]
            status, log = person.api(
                "GET", f"{ctx.control_api}/api/v1/organizations/{org}/audit-events?limit=100"
            )
            expect(status == 200, status)
            for secret in secrets_in_play:
                expect(secret not in json.dumps(log), "a secret is in the audit log")
        # and the database holds sealed blobs only
        for secret in (ctx.first_provider_key, ctx.second_provider_key):
            plain = ctx.sql(
                "SELECT count(*) FROM provider_accounts "
                "WHERE position(convert_to(:'s', 'UTF8') in secret_sealed) > 0",
                s=secret,
            )
            expect(plain == "0", f"{plain} accounts hold a credential in the clear")
        expect(
            ctx.sql(
                "SELECT count(*) FROM virtual_api_keys WHERE key_hash = :'k' OR key_prefix = :'k'",
                k=world.bob_key,
            )
            == "0",
            "a virtual key is stored in the clear",
        )
        sealed = ctx.sql(
            "SELECT count(*) FROM provider_accounts WHERE secret_sealed IS NOT NULL "
            "AND convert_from(substring(secret_sealed from 1 for 4), 'UTF8') <> 'TXV1'"
        )
        expect(sealed == "0", f"{sealed} credentials are not in the sealed format")

    def a_credential_copied_to_another_row_does_not_open() -> None:
        # What stops one organization's stored credential working on another's account:
        # it is bound to its own organization and account, so a copied blob is refused.
        alice_provider, bob_provider = world.ids["alice_provider"], world.ids["bob_provider"]
        original = ctx.sql(
            "SELECT encode(secret_sealed, 'hex') FROM provider_accounts WHERE id = :'id'",
            id=alice_provider,
        )
        expect(original != "", "Alice's provider has no credential to restore")
        try:
            ctx.sql(
                "UPDATE provider_accounts SET secret_sealed = "
                "(SELECT secret_sealed FROM provider_accounts WHERE id = :'source') "
                "WHERE id = :'target'",
                source=bob_provider,
                target=alice_provider,
            )
            wait_for_the_catalog()
            ctx.http("POST", f"{ctx.mock}/_mock/reset")
            status, _, body = ctx.http(
                "POST",
                f"{ctx.gateway}/v1/chat/completions",
                {"model": "mock-fast", "messages": [{"role": "user", "content": "Say hello."}]},
                {"Authorization": f"Bearer {ctx.alice_virtual_key}"},
            )
            expect(status == 500 and body["error"]["code"] == "INTERNAL_ERROR", (status, body))
            expect("credential" in body["error"]["message"], body)
            expect(
                ctx.http("GET", f"{ctx.mock}/_mock/stats")[2]["requests_total"] == 0,
                "the provider was called",
            )
            # the verification path refuses it the same way, naming nothing
            status, verdict = need(world.alice).api(
                "POST", f"{ctx.control_api}/api/v1/providers/{alice_provider}/test"
            )
            expect(
                status == 200 and verdict["error_code"] == "CREDENTIAL_UNREADABLE",
                (status, verdict),
            )
        finally:
            ctx.sql(
                "UPDATE provider_accounts SET secret_sealed = decode(:'blob', 'hex') "
                "WHERE id = :'id'",
                blob=original,
                id=alice_provider,
            )
            wait_for_the_catalog()  # so no later check meets the copied credential
        # the failed check above marked the account failed; verifying it again puts it back
        status, verdict = need(world.alice).api(
            "POST", f"{ctx.control_api}/api/v1/providers/{alice_provider}/test"
        )
        expect(
            status == 200 and verdict["ok"] is True,
            ("restored, but it does not verify", status, verdict),
        )
        status, _, body = ctx.http(
            "POST",
            f"{ctx.gateway}/v1/chat/completions",
            {"model": "mock-fast", "messages": [{"role": "user", "content": "Say hello."}]},
            {"Authorization": f"Bearer {ctx.alice_virtual_key}"},
        )
        expect(status == 200, ("restored, but the call still fails", status, body))

    def revoking_a_key_stops_it_at_once() -> None:
        bob = need(world.bob)
        project = world.ids["bob_project"]
        status, extra = bob.api(
            "POST", f"{ctx.control_api}/api/v1/projects/{project}/keys", {"name": "short-lived"}
        )
        expect(status == 201, (status, extra))
        auth = {"Authorization": f"Bearer {extra['secret']}"}
        body = {"model": "bob-model", "messages": [{"role": "user", "content": "Say hello."}]}
        expect(
            ctx.http("POST", f"{ctx.gateway}/v1/chat/completions", body, auth)[0] == 200, "new key"
        )
        status, _ = bob.api(
            "DELETE", f"{ctx.control_api}/api/v1/projects/{project}/keys/{extra['id']}"
        )
        expect(status == 204, status)
        status, _, answer = ctx.http("POST", f"{ctx.gateway}/v1/chat/completions", body, auth)
        expect(status == 401 and answer["error"]["code"] == "UNAUTHORIZED", (status, answer))
        # a key's last use is recorded off the request path, so it shows up shortly after
        deadline = time.monotonic() + 90
        used = None
        while time.monotonic() < deadline:
            status, listing = bob.api("GET", f"{ctx.control_api}/api/v1/projects/{project}/keys")
            used = next(
                (k for k in listing["data"] if k["id"] != extra["id"] and k["last_used_at"]), None
            )
            if used is not None:
                break
            time.sleep(1)
        expect(used is not None, "the key that served requests never got a last-used time")

    register(
        "the web console sends a signed-out visitor to sign in, with security headers",
        console_needs_sign_in,
    )
    register(
        "sign-in refuses a cross-site post, a wrong password and a chosen redirect",
        sign_in_resists_forgery_and_guessing,
    )
    register(
        "signing in starts an HttpOnly session and the console is never cached",
        sign_in_starts_a_session,
    )
    register(
        "a second person signs up and sets up their own organization and project",
        a_second_person_sets_up_their_own_organization,
    )
    register(
        "the second organization verifies its provider through the gateway; "
        "bad credentials and hosts are refused",
        the_second_organization_verifies_its_provider_through_the_gateway,
    )
    register(
        "the second organization configures a model, a policy and a key, "
        "and routes with its own credential",
        the_second_organization_configures_a_model_and_routes_with_its_own_key,
    )
    register(
        "each organization's calls reach the provider with that organization's credential only",
        each_organization_uses_its_own_credential,
    )
    register(
        "neither organization can route to, or even list, the other's models",
        neither_can_route_to_the_others_models,
    )
    register(
        "neither organization can read or change the other's resources in the control API",
        neither_can_reach_the_others_resources_in_the_control_api,
    )
    register(
        "each console shows its own organization's data and none of the other's",
        each_console_shows_only_its_own_organization,
    )
    register(
        "a viewer is refused what the role excludes, and the console does not offer it",
        a_role_decides_what_a_member_can_do,
    )
    register(
        "revoking a key stops it on the next request, and last use is recorded",
        revoking_a_key_stops_it_at_once,
    )
    register(
        "deleting a deployment and then its provider destroys the stored credential",
        deleting_a_provider_destroys_its_credential,
    )
    register(
        "credentials are stored sealed and never appear in a response, a page or the audit log",
        credentials_are_sealed_and_never_shown,
    )
    register(
        "a stored credential copied to another organization's account does not open",
        a_credential_copied_to_another_row_does_not_open,
    )
    return world
