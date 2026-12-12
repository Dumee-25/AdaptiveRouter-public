"""Security regressions for the control API (SPEC.md 13.5, 18; docs/operations/threat-model.md).

Tenant isolation, the role boundary, CSRF and audit coverage have their own files; this
one checks what is left: no browser can read the API across origins, and passwords,
session tokens and provider secrets never reach a log, whatever the request does.
"""

import logging

import pytest

from app.identity.sessions import SESSION_COOKIE
from tests.conftest import ActorFactory, create_org, create_project

SECRET = "sk-SENTINEL-provider-secret-for-the-log-test"
WRONG_PASSWORD = "SENTINEL wrong password typed by someone"


@pytest.mark.parametrize("path", ["/api/v1/auth/login", "/api/v1/me", "/health/ready"])
def test_no_browser_can_read_the_api_across_origins(people: ActorFactory, path: str) -> None:
    client = people.anonymous().client
    preflight = client.options(
        path,
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type, x-csrf-token",
        },
    )
    assert "access-control-allow-origin" not in preflight.headers
    assert "access-control-allow-credentials" not in preflight.headers


def test_passwords_sessions_and_secrets_never_reach_the_log(
    people: ActorFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        owner = people("owner@example.com")
        session_cookie = owner.client.cookies.get(SESSION_COOKIE) or ""
        org = create_org(owner)
        project = create_project(owner, org["id"])
        account = owner.post(
            "/api/v1/providers",
            {
                "organization_id": org["id"],
                "name": "mock",
                "vendor": "openai",
                "base_url": "http://api.example.com",
                "secret": SECRET,
            },
        )
        key = owner.post(f"/api/v1/projects/{project['id']}/keys", {"name": "app"})
        stranger = people.anonymous()
        stranger.client.post(
            "/api/v1/auth/login", json={"email": owner.email, "password": WRONG_PASSWORD}
        )
        owner.post(
            "/api/v1/auth/password",
            {"current_password": WRONG_PASSWORD, "new_password": WRONG_PASSWORD},
        )

    assert account.status_code == 201, account.text
    assert key.status_code == 201, key.text
    plaintext_key = key.json()["secret"]
    logged = caplog.text
    for value in (SECRET, WRONG_PASSWORD, owner.password, plaintext_key):
        assert value not in logged
    if session_cookie:
        assert session_cookie not in logged
    assert SECRET not in account.text
