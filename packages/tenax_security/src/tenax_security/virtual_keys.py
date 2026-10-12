"""Virtual API key format, generation and hashing (SPEC.md section 13.2).

A virtual key is ``tx_<live|test>_<random>``. It is a long random string, so a
plain SHA-256 is enough to look it up (there is nothing to brute-force). Only
the hash and a short prefix are stored, so a database leak does not leak usable
keys; the key itself is shown once, when it is created.
"""

import hashlib
import re
import secrets
from typing import Literal

KEY_PATTERN = re.compile(r"^tx_(live|test)_[A-Za-z0-9_-]{32,128}$")
PREFIX_LENGTH = 12
KeyEnvironment = Literal["live", "test"]


def is_valid_key_format(key: str) -> bool:
    return KEY_PATTERN.fullmatch(key) is not None


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_prefix(key: str) -> str:
    return key[:PREFIX_LENGTH]


def generate_key(environment: KeyEnvironment) -> str:
    """A new key: 256 bits from the operating system's CSPRNG, URL-safe (43 characters)."""
    return f"tx_{environment}_{secrets.token_urlsafe(32)}"
