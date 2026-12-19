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


# --- the SSRF harness: other spellings of addresses Tenax must never call ------------------


@pytest.mark.parametrize(
    "host",
    [
        "2852039166",  # 169.254.169.254 as one decimal number
        "0xa9fea9fe",  # ...as hexadecimal
        "0251.0376.0251.0376",  # ...as octal octets
        "169.254.43518",  # ...with the last two octets merged
        "0x7f.1",  # 127.0.0.1, abbreviated
        "017700000001",  # 127.0.0.1 in octal
    ],
)
def test_numeric_spellings_of_an_address_are_refused_even_if_allowlisted(host: str) -> None:
    with pytest.raises(EgressError, match="canonical"):
        validate_upstream_url(f"http://{host}/", allowed_hosts={host}, require_https=False)


@pytest.mark.parametrize(
    "address",
    [
        "[::ffff:169.254.169.254]",
        "[::ffff:a9fe:a9fe]",
        "[::ffff:100.100.100.200]",
        "[fe80::1]",
        "[ff02::1]",
        "[::]",
    ],
)
def test_ipv6_forms_of_blocked_addresses_are_refused_even_if_allowlisted(address: str) -> None:
    host = address.strip("[]")
    with pytest.raises(EgressError, match="never an allowed"):
        validate_upstream_url(f"http://{address}/", allowed_hosts={host}, require_https=False)


@pytest.mark.parametrize(
    "url",
    [
        "http://m\u043eck-llm:8090",  # a Cyrillic o
        "http://mock-llm%2Eevil.net",  # an encoded dot
        "http://mock-llm\\@evil.net",  # a backslash before @
        "http://evil.net\\@mock-llm",
        "http://mock-llm:8090@evil.net",  # the allowed name as a user name
        "http://evil.net#@mock-llm",
        "http://evil.net?@mock-llm",
        "http://mock-llm.evil.net",
        "http://evil.net/mock-llm",
        "http://[::1]:8090",
        "http://127.0.0.1:8090",
        "http://localhost:8090",
        "http://0177.0.0.1",
        "http:///mock-llm",
        "//mock-llm:8090",
        "mock-llm:8090",
    ],
)
def test_tricks_that_end_somewhere_else_are_refused(url: str) -> None:
    with pytest.raises(EgressError):
        check(url)
