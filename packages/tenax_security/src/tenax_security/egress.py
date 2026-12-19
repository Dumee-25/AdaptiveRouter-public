"""Where Tenax is allowed to connect (SPEC.md sections 6.4 and 13.4).

A request must never be able to make the gateway call an arbitrary address.
Upstream URLs are chosen by an organization's administrators, so each one is
checked against an explicit, operator-controlled host allowlist when it is saved
and again when it is used. The allowlist is mandatory: an empty one permits
nothing, so a missing setting cannot open egress.

The allowlist names *hosts the operator has approved* (a provider's API host, a
local inference server). An organization administrator can choose among them but
can never add one, which is what keeps a tenant from pointing Tenax at an
internal address.
"""

import ipaddress
import re
from collections.abc import Collection
from urllib.parse import urlsplit

# Cloud metadata endpoints are never reachable, even if someone allowlists them.
_METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(address)
    for address in ("169.254.169.254", "fd00:ec2::254", "100.100.100.200")
)


# Hosts made only of digits, dots and hex notation: numeric spellings of an address.
_NUMERIC_HOST = re.compile(r"(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}")


class EgressError(ValueError):
    """An upstream URL that Tenax must not call."""


def parse_allowed_hosts(value: str) -> frozenset[str]:
    return frozenset(host.strip().lower().rstrip(".") for host in value.split(",") if host.strip())


def validate_upstream_url(url: str, *, allowed_hosts: Collection[str], require_https: bool) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise EgressError("only http and https upstream URLs are allowed")
    if require_https and parts.scheme != "https":
        raise EgressError("upstream URLs must use https in this environment")
    if parts.username or parts.password:
        raise EgressError("upstream URLs must not embed credentials")
    if parts.query or parts.fragment:
        raise EgressError("upstream URLs must not carry a query or fragment")

    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise EgressError("upstream URL has no host")

    if any(ord(character) > 127 or character.isspace() for character in host):
        # A look-alike name (another script's letters) or one with hidden whitespace.
        raise EgressError("upstream host names must be plain ASCII")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        if _NUMERIC_HOST.fullmatch(host):
            # 2852039166, 0xA9FEA9FE or 0251.0376.0251.0376: other spellings of an IPv4
            # address that some resolvers accept. Only the dotted-decimal form is allowed.
            raise EgressError(f"{host} is not a canonical address") from None
    if address is not None:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            # ::ffff:169.254.169.254 is the IPv4 address in an IPv6 wrapper.
            address = address.ipv4_mapped
        if (
            address in _METADATA_ADDRESSES
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
        ):
            raise EgressError(f"{host} is never an allowed upstream address")

    if host not in {allowed.lower().rstrip(".") for allowed in allowed_hosts}:
        raise EgressError(f"{host} is not in the upstream host allowlist")
