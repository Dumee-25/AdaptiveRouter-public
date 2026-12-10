import pytest

from tenax_security.egress import EgressError, parse_allowed_hosts, validate_upstream_url

ALLOWED = frozenset({"mock-llm", "host.docker.internal", "api.example.com"})


def check(url: str, *, require_https: bool = False) -> None:
    validate_upstream_url(url, allowed_hosts=ALLOWED, require_https=require_https)


@pytest.mark.parametrize(
    "url",
    [
        "http://mock-llm:8090",
        "http://mock-llm:8090/",
        "http://MOCK-LLM:8090",
        "https://api.example.com",
        "http://host.docker.internal:11434",
        "http://mock-llm.:8090",
    ],
)
def test_allows_listed_hosts(url: str) -> None:
    check(url)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://evil.example.net", "allowlist"),
        ("http://mock-llm.evil.net", "allowlist"),
        ("http://sub.mock-llm", "allowlist"),
        ("ftp://mock-llm", "http and https"),
        ("file:///etc/passwd", "http and https"),
        ("http://user:pw@mock-llm:8090", "credentials"),
        ("http://mock-llm:8090/?next=http://evil", "query"),
        ("http://mock-llm:8090/#frag", "query"),
        ("http://", "no host"),
    ],
)
def test_rejects_everything_else(url: str, reason: str) -> None:
    with pytest.raises(EgressError, match=reason):
        check(url)


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "[fd00:ec2::254]",
        "100.100.100.200",
        "169.254.10.10",
        "0.0.0.0",  # noqa: S104  (an address under test, not a bind)
        "224.0.0.1",
    ],
)
def test_metadata_and_link_local_addresses_are_blocked_even_if_allowlisted(address: str) -> None:
    host = address.strip("[]")
    with pytest.raises(EgressError, match="never an allowed"):
        validate_upstream_url(
            f"http://{address}/", allowed_hosts=frozenset({host}), require_https=False
        )


def test_https_can_be_required() -> None:
    check("https://api.example.com", require_https=True)
    with pytest.raises(EgressError, match="https"):
        check("http://mock-llm:8090", require_https=True)


def test_an_empty_allowlist_permits_nothing() -> None:
    with pytest.raises(EgressError, match="allowlist"):
        validate_upstream_url(
            "http://mock-llm:8090", allowed_hosts=frozenset(), require_https=False
        )


def test_the_allowlist_is_parsed_loosely_but_compared_exactly() -> None:
    assert parse_allowed_hosts(" Mock-LLM , host.docker.internal.,, ") == frozenset(
        {"mock-llm", "host.docker.internal"}
    )
    assert parse_allowed_hosts("") == frozenset()
