"""Virtual API key format and hashing (SPEC.md section 13.2).

A virtual key is ``tx_<live|test>_<random>``. It is a long random string, so a
plain SHA-256 is enough to store (there is nothing to brute-force). Only the
hash and a short prefix are stored; the key is shown once and never again.

The gateway has its own copy of ``hash_key`` (``services/gateway/app/auth/keys.py``).
Both services test the same vector, so they cannot drift apart unnoticed.
"""

import hashlib
import re

KEY_PATTERN = re.compile(r"^tx_(live|test)_[A-Za-z0-9_-]{32,128}$")
PREFIX_LENGTH = 12


def is_valid_key_format(key: str) -> bool:
    return KEY_PATTERN.fullmatch(key) is not None


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_prefix(key: str) -> str:
    return key[:PREFIX_LENGTH]
