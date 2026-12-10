"""build_catalog: how catalog rows become the router's candidates and the adapter's deployments."""

import logging
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.routing.catalog_store import CatalogRow, CatalogRules, build_catalog

ORG = uuid.UUID(int=1)
RULES = CatalogRules(
    allowed_hosts=frozenset({"upstream.test"}),
    require_https=False,
    connect_timeout_seconds=1.0,
    first_byte_timeout_seconds=2.0,
    stream_idle_timeout_seconds=3.0,
    request_deadline_seconds=10.0,
)


def row(alias: str = "fast", name: str = "deployment-a", **overrides: object) -> CatalogRow:
    base = CatalogRow(
        alias=alias,
        priority=0,
        deployment_id=uuid.uuid5(uuid.NAMESPACE_URL, f"deployment/{name}"),
        org_id=ORG,
        deployment_name=name,
        model_id=f"model-of-{name}",
        region=None,
        region_verified=False,
        enabled=True,
        capability_version=1,
        connect_timeout_seconds=None,
        first_byte_timeout_seconds=None,
        stream_idle_timeout_seconds=None,
        request_deadline_seconds=None,
        latency_prior=None,
        reliability_prior=None,
        provider_account_id=uuid.uuid5(uuid.NAMESPACE_URL, f"account/{name}"),
        provider_type="openai_compatible",
        vendor="acme",
        base_url="http://upstream.test/v1",
        provider_status="active",
        sealed_credential=b"sealed",
        capabilities={"chat": True, "streaming": True, "system_messages": True},
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def test_an_empty_set_of_rows_is_an_empty_catalog() -> None:
    catalog = build_catalog([], RULES)

    assert catalog.deployments == ()
    assert dict(catalog.candidates) == {}


def test_one_entry_per_alias_in_alias_order() -> None:
    catalog = build_catalog([row("zeta", "z1"), row("alpha", "a1"), row("mid", "m1")], RULES)

    assert [d.alias for d in catalog.deployments] == ["alpha", "mid", "zeta"]
    assert set(catalog.candidates) == {"alpha", "mid", "zeta"}


def test_the_deployment_carries_what_the_adapter_and_the_credential_need() -> None:
    catalog = build_catalog([row("fast", "a1")], RULES)

    deployment = catalog.get("fast")
    assert deployment is not None
    assert deployment.model == "model-of-a1"
    assert deployment.provider_type == "openai_compatible"
    assert deployment.org_id == ORG
    assert deployment.sealed_credential == b"sealed"
    assert deployment.api_key is None  # opened per call, never here
    assert (deployment.connect_timeout_seconds, deployment.first_byte_timeout_seconds) == (1.0, 2.0)
    assert (deployment.stream_idle_timeout_seconds, deployment.request_deadline_seconds) == (
        3.0,
        10.0,
    )


def test_the_candidate_is_described_by_its_vendor_not_its_provider_type() -> None:
    catalog = build_catalog([row("fast", vendor="acme")], RULES)

    assert catalog.candidates["fast"].provider == "acme"


def test_ties_in_priority_go_to_the_deployment_name() -> None:
    rows = [
        row("fast", "b-model", priority=1),
        row("fast", "a-model", priority=1),
        row("fast", "z-model", priority=0, enabled=False),
    ]

    catalog = build_catalog(rows, RULES)

    deployment = catalog.get("fast")
    assert deployment is not None
    assert deployment.model == "model-of-a-model"  # z is disabled; a and b tie, a wins by name


def test_with_nothing_usable_the_primary_is_kept_disabled() -> None:
    rows = [
        row("fast", "second", priority=1, enabled=False),
        row("fast", "first", priority=0, provider_status="failed"),
    ]

    catalog = build_catalog(rows, RULES)

    deployment = catalog.get("fast")
    assert deployment is not None
    assert deployment.model == "model-of-first"
    assert catalog.candidates["fast"].enabled is False


def test_a_price_needs_all_three_parts_and_is_otherwise_unknown() -> None:
    priced = row(
        "priced",
        "p1",
        rate_currency="USD",
        rate_input_per_million=Decimal("0.2"),
        rate_output_per_million=Decimal("0.6"),
        rate_source="provider_published",
        rate_verified=True,
        rate_valid_from=date(2026, 9, 1),
    )
    partial = row("partial", "p2", rate_currency="USD", rate_input_per_million=Decimal("0.2"))
    unpriced = row("unpriced", "p3")

    catalog = build_catalog([priced, partial, unpriced], RULES)

    rate = catalog.candidates["priced"].rate_card
    assert rate is not None
    assert (rate.input_per_million, rate.output_per_million) == (Decimal("0.2"), Decimal("0.6"))
    assert (rate.source, rate.verified) == ("provider_published", True)
    assert rate.effective_from == date(2026, 9, 1)
    assert catalog.candidates["partial"].rate_card is None
    assert catalog.candidates["unpriced"].rate_card is None


def test_a_latency_prior_is_read_and_marked_by_its_source() -> None:
    prior = {"ttfb_ms": 300, "ms_per_output_token": "20.5", "source": "measured", "verified": True}

    catalog = build_catalog([row("fast", latency_prior=prior)], RULES)

    latency = catalog.candidates["fast"].latency
    assert latency is not None
    assert (latency.ttfb_ms, latency.ms_per_output_token) == (300, Decimal("20.5"))
    assert (latency.source, latency.verified) == ("measured", True)


@pytest.mark.parametrize(
    "prior",
    [{"ttfb_ms": "soon"}, {"ms_per_output_token": 1}, {"ttfb_ms": 10, "ms_per_output_token": "x"}],
)
def test_an_unreadable_latency_prior_is_ignored_not_fatal(
    prior: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="tenax.gateway.catalog"):
        catalog = build_catalog([row("fast", latency_prior=prior)], RULES)

    assert catalog.candidates["fast"].latency is None
    assert catalog.candidates["fast"].enabled is True  # the alias still works, unmeasured


def test_the_reason_an_alias_is_unroutable_is_logged_without_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="tenax.gateway.catalog"):
        build_catalog([row("fast", base_url="http://internal.test/v1")], RULES)

    assert "alias fast is not routable" in caplog.text
    assert "sealed" not in caplog.text


def test_capability_flags_default_to_unsupported() -> None:
    catalog = build_catalog([row("fast", capabilities={"chat": True})], RULES)

    deployment = catalog.get("fast")
    assert deployment is not None
    assert deployment.capabilities.chat is True
    assert deployment.capabilities.streaming is False
    assert deployment.capabilities.stream_usage is False
    assert deployment.capabilities.system_messages is False
    assert deployment.capabilities.developer_role is False
