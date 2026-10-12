import json
from pathlib import Path
from typing import Any

import pytest

from app.catalog import CatalogConfig, CatalogError, build_catalog, load_catalog
from app.settings import Settings

CAPS = {"chat": True, "streaming": True, "system_messages": True}


def entry(alias: str = "mock-ok", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "alias": alias,
        "provider_type": "openai_compatible",
        "base_url": "http://mock-llm:8090",
        "model": "mock-llm-1",
        "capabilities": CAPS,
    }
    return {**base, **overrides}


def catalog_json(*deployments: dict[str, Any], default: str = "mock-ok") -> str:
    return json.dumps({"default_alias": default, "deployments": list(deployments)})


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"upstream_allowed_hosts": "mock-llm,host.docker.internal"}
    return Settings(**{**values, **overrides})


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "deployments.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_a_catalog_and_applies_default_timeouts(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        catalog_json(
            entry(), entry("mock-slow", connect_timeout_seconds=0.5, first_byte_timeout_seconds=1)
        ),
    )

    catalog = load_catalog(path, settings=settings())

    assert [d.alias for d in catalog.deployments] == ["mock-ok", "mock-slow"]
    assert catalog.default.alias == "mock-ok"
    assert catalog.get("mock-slow") is not None
    assert catalog.get("nope") is None
    ok, slow = catalog.deployments
    assert ok.first_byte_timeout_seconds == 12.0  # the global default
    assert slow.first_byte_timeout_seconds == 1.0  # the per-deployment override
    assert ok.capabilities.streaming is True
    assert ok.capabilities.developer_role is False  # undeclared means unsupported


def test_credentials_come_from_the_environment_and_never_print() -> None:
    config = CatalogConfig.model_validate_json(catalog_json(entry(api_key_env="LOCAL_KEY")))

    catalog = build_catalog(config, settings=settings(), environ={"LOCAL_KEY": "s3cr3t-value"})

    deployment = catalog.default
    assert deployment.api_key == "s3cr3t-value"
    assert "s3cr3t-value" not in repr(deployment)


def test_a_missing_credential_variable_stops_startup() -> None:
    config = CatalogConfig.model_validate_json(catalog_json(entry(api_key_env="LOCAL_KEY")))

    with pytest.raises(CatalogError, match="LOCAL_KEY is not set"):
        build_catalog(config, settings=settings(), environ={})


def test_hosts_outside_the_allowlist_stop_startup() -> None:
    config = CatalogConfig.model_validate_json(
        catalog_json(entry(base_url="http://169.254.169.254/latest"))
    )

    with pytest.raises(CatalogError, match="never an allowed"):
        build_catalog(config, settings=settings(), environ={})


def test_an_empty_allowlist_stops_startup() -> None:
    config = CatalogConfig.model_validate_json(catalog_json(entry()))

    with pytest.raises(CatalogError, match="allowlist"):
        build_catalog(config, settings=Settings(), environ={})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (catalog_json(entry(), entry()), "duplicate aliases"),
        (catalog_json(entry(), default="missing"), "is not a deployment alias"),
        (catalog_json(entry("tenax/auto")), "alias"),
        (catalog_json(entry("Has-Capitals")), "alias"),
        (catalog_json(entry(provider_type="anthropic")), "provider_type"),
        (catalog_json(entry(unexpected=1)), "unexpected"),
        (catalog_json(), "deployments"),
        ("{not json", "invalid deployment catalog"),
    ],
)
def test_invalid_catalogs_are_rejected_with_a_reason(
    tmp_path: Path, text: str, message: str
) -> None:
    with pytest.raises(CatalogError, match=message):
        load_catalog(write(tmp_path, text), settings=settings())


def test_the_request_deadline_defaults_and_can_be_overridden_per_deployment(
    tmp_path: Path,
) -> None:
    path = write(
        tmp_path,
        catalog_json(
            entry(),
            entry("patient", first_byte_timeout_seconds=60, request_deadline_seconds=120),
        ),
    )

    ok, patient = load_catalog(path, settings=settings()).deployments

    assert ok.request_deadline_seconds == 25.0  # the global default
    assert patient.request_deadline_seconds == 120.0
    assert patient.first_byte_timeout_seconds == 60.0


@pytest.mark.parametrize(
    "overrides",
    [
        # a first-byte allowance longer than the overall deadline can never apply
        {"first_byte_timeout_seconds": 60},
        # connect must be shorter than first byte
        {"connect_timeout_seconds": 5, "first_byte_timeout_seconds": 5},
        {"connect_timeout_seconds": 20},
    ],
)
def test_an_inconsistent_timeout_budget_stops_startup(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    path = write(tmp_path, catalog_json(entry(**overrides)))

    with pytest.raises(CatalogError, match="connect < first byte <= request deadline"):
        load_catalog(path, settings=settings())


def test_a_missing_file_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="cannot read the deployment catalog"):
        load_catalog(tmp_path / "absent.json", settings=settings())
