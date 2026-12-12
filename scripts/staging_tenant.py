"""Set up one organization in staging, the way a new pilot customer would.

Run by ``staging.py check`` inside the control-api container (piped to ``python -``), so
it reaches the control API on the private network as the console's server does. Standard
library only. Inputs come from the environment, never from arguments: the operator
account's e-mail and password, the mock upstream's generated key, and a suffix that makes
names unique. Prints one JSON line: the new key (consumed by the caller, never shown), the
organization id and the provider's verification status.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import urllib.error
import urllib.request
from typing import Any

BASE = "http://127.0.0.1:8081/api/v1"

POLICY: dict[str, Any] = {
    "schema_version": 1,
    "name": "staging",
    "routing": {
        "strategy": "priority",
        "allowed_model_aliases": ["mock-fast"],
        "priority_order": ["mock-fast"],
        "output_token_estimate": {
            "source": "rolling_average",
            "min_samples": 5,
            "default_output_tokens": 100,
            "max_output_tokens_bound": 1024,
        },
    },
    "constraints": {
        "max_estimated_request_cost_usd": "1.00",
        "deadline_ms": 25000,
        "provider_allowlist": ["mock"],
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


class _PrivateNetworkPolicy(http.cookiejar.DefaultCookiePolicy):
    """Send the session cookie over the private network's plain HTTP.

    The cookie is `Secure` because browsers reach the console over HTTPS; this script
    talks to the control API from inside its own container, where there is no TLS.
    """

    def return_ok_secure(
        self, cookie: http.cookiejar.Cookie, request: urllib.request.Request
    ) -> bool:
        return True


class Api:
    def __init__(self) -> None:
        jar = http.cookiejar.CookieJar(policy=_PrivateNetworkPolicy())
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.csrf: str | None = None

    def call(self, method: str, path: str, body: object = None) -> Any:
        headers = {"Content-Type": "application/json"}
        if self.csrf:
            headers["x-csrf-token"] = self.csrf
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(  # noqa: S310 - BASE is fixed
            BASE + path, data=data, method=method, headers=headers
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                status, text = response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            status, text = error.code, error.read().decode()
        if status not in (200, 201):
            raise SystemExit(f"{method} {path}: {status} {text[:300]}")
        return json.loads(text) if text else None


def main() -> None:
    api = Api()
    email, password = os.environ["CHECK_EMAIL"], os.environ["CHECK_PASSWORD"]
    api.csrf = api.call("POST", "/auth/login", {"email": email, "password": password})["csrf_token"]
    org = api.call(
        "POST", "/organizations", {"name": f"Staging check {os.environ['CHECK_SUFFIX']}"}
    )
    project = api.call(
        "POST",
        "/projects",
        {"organization_id": org["id"], "name": "staging-check", "environment": "staging"},
    )
    provider = api.call(
        "POST",
        "/providers",
        {
            "organization_id": org["id"],
            "name": "mock-llm",
            "vendor": "mock",
            "base_url": "http://mock-llm:8090",
            "secret": os.environ["CHECK_MOCK_KEY"],
        },
    )
    verified = api.call("POST", f"/providers/{provider['id']}/test")
    deployment = api.call(
        "POST",
        "/deployments",
        {
            "organization_id": org["id"],
            "provider_account_id": provider["id"],
            "name": "mock-fast",
            "model_id": "mock-llm-1",
            "capabilities": {"chat": True, "streaming": True, "system_messages": True},
            "region": "local",
            "rate_card": {"input_per_million": "0.10", "output_per_million": "0.40"},
            # The policy has a deadline, so routing needs a declared latency.
            "latency_prior": {"ttfb_ms": 200, "ms_per_output_token": "5"},
        },
    )
    project_path = f"/projects/{project['id']}"
    api.call(
        "PUT",
        f"{project_path}/aliases/mock-fast",
        {"deployments": [{"deployment_id": deployment["id"]}]},
    )
    # Publishing adds an inactive version; activating it is the step that serves.
    published = api.call("POST", f"{project_path}/policies", {"document": POLICY})
    version = published["version"]
    api.call("POST", f"{project_path}/policies/{POLICY['name']}/versions/{version}/activate")
    api.call("PUT", f"{project_path}/default-policy", {"policy": "staging"})
    key = api.call("POST", f"{project_path}/keys", {"name": "staging-check"})
    print(
        json.dumps({"key": key["secret"], "org_id": org["id"], "verification": verified["status"]})
    )


if __name__ == "__main__":
    main()
