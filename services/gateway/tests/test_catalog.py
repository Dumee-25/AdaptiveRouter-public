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
        "provider": "mock",
        "provider_type": "openai_compatible",
        "base_url": "http://mock-llm:8090",
        "model": "mock-llm-1",
        "capabilities": CAPS,
    }
    return {**base, **overrides}


def catalog_json(*deployments: dict[str, Any], **top_level: Any) -> str:
    return json.dumps({**top_level, "deployments": list(deployments)})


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

    deployment = catalog.deployments[0]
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
        # the Phase 1 default_alias is gone: routing chooses
        (catalog_json(entry(), default_alias="mock-ok"), "default_alias"),
        (catalog_json({**entry(), "provider": None}), "provider"),
        (catalog_json(entry(provider="Has Capitals")), "provider"),
        (catalog_json(entry(reliability_prior=1.5)), "reliability_prior"),
        (
            catalog_json(
                entry(
                    rate_card={
                        "currency": "USD",
                        "input_per_million": "-1",
                        "output_per_million": "1",
                        "source": "admin_declared",
                    }
                )
            ),
            "input_per_million",
        ),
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


# --- what the router is told ---------------------------------------------------------------


def test_routing_facts_become_a_candidate_for_the_router(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        catalog_json(
            entry(
                "priced",
                provider="ollama",
                region="eu-west",
                region_verified=True,
                capability_version=3,
                max_output_tokens=2048,
                context_window=8192,
                reliability_prior=0.92,
                rate_card={
                    "currency": "USD",
                    "input_per_million": "0.15",
                    "output_per_million": "0.6",
                    "source": "admin_declared",
                    "verified": False,
                    "effective_from": "2026-10-01",
                },
                latency_prior={
                    "ttfb_ms": 250,
                    "ms_per_output_token": "6.5",
                    "source": "admin_declared",
                },
            ),
        ),
    )

    candidate = load_catalog(path, settings=settings()).candidates["priced"]

    assert candidate.provider == "ollama"
    assert (candidate.region, candidate.region_verified) == ("eu-west", True)
    assert candidate.capability_version == 3
    assert candidate.capabilities.chat is True
    assert candidate.capabilities.developer_role is False
    assert candidate.capabilities.max_output_tokens == 2048
    assert candidate.capabilities.context_window == 8192
    assert candidate.reliability == 0.92
    assert candidate.enabled is True
    assert candidate.rate_card is not None
    assert str(candidate.rate_card.input_per_million) == "0.15"  # Decimal, not a float
    assert str(candidate.rate_card.output_per_million) == "0.6"
    assert candidate.rate_card.verified is False
    assert candidate.latency is not None
    assert (candidate.latency.ttfb_ms, str(candidate.latency.ms_per_output_token)) == (250, "6.5")


def test_a_deployment_without_facts_is_still_callable_but_has_nothing_to_route_on(
    tmp_path: Path,
) -> None:
    catalog = load_catalog(write(tmp_path, catalog_json(entry())), settings=settings())

    candidate = catalog.candidates["mock-ok"]

    assert candidate.rate_card is None  # so the router will never choose it
    assert candidate.latency is None
    assert candidate.reliability is None
    assert candidate.region is None


def test_every_deployment_gets_a_candidate(tmp_path: Path) -> None:
    path = write(tmp_path, catalog_json(entry(), entry("other")))

    catalog = load_catalog(path, settings=settings())

    assert set(catalog.candidates) == {"mock-ok", "other"}


# --- the development catalog ------------------------------------------------------------------

DEV_CATALOG = Path(__file__).resolve().parents[1] / "config" / "deployments.dev.json"


def test_the_development_catalog_is_valid_and_its_routed_pool_is_routable() -> None:
    catalog = load_catalog(
        DEV_CATALOG, settings=settings(upstream_allowed_hosts="mock-llm,host.docker.internal")
    )

    # The pool the seeded policies route among: priced, timed and with a vendor.
    for alias in ("mock-economy", "mock-fast", "mock-premium", "local"):
        candidate = catalog.candidates[alias]
        assert candidate.rate_card is not None, alias
        assert candidate.latency is not None, alias
        assert candidate.reliability is not None, alias
        assert candidate.region_verified, alias
    # Every deployment is callable by name under the seeded policies.
    assert all(c.rate_card and c.latency for c in catalog.candidates.values())
    # A local model is priced only because an admin declared a figure.
    local = catalog.candidates["local"]
    assert local.provider == "ollama"
    assert local.rate_card is not None
    assert local.rate_card.source == "admin_declared"
    assert local.rate_card.verified is False
