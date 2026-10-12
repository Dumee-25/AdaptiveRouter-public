"""Virtual API key format and hashing (SPEC.md section 13.2).

A virtual key is ``tx_<live|test>_<random>``. It is a long random string, so a
plain SHA-256 is enough to look it up (there is nothing to brute-force). Only
the hash is stored, so a database leak does not leak usable keys.

``hash_key`` must match the control API's copy
(``services/control_api/app/virtual_keys.py``). Both services assert the same
test vector, so they cannot drift apart unnoticed.
"""

import hashlib
import re

KEY_PATTERN = re.compile(r"^tx_(live|test)_[A-Za-z0-9_-]{32,128}$")


def is_valid_key_format(key: str) -> bool:
    return KEY_PATTERN.fullmatch(key) is not None


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()
