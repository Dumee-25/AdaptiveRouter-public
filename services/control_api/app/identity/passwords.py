"""Password hashing (SPEC.md section 13.5: auth/session test suite).

argon2id through ``argon2-cffi`` with its recommended low-memory profile. The
service also owns one pre-computed hash that is verified when an account does
not exist, so "unknown e-mail" and "wrong password" take comparable time and
cannot be told apart by timing.
"""

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# A syntactically valid, unguessable password that no account has.
_DUMMY_PASSWORD = "tenax-no-such-account-0e6f1b53"  # noqa: S105  (a decoy, not a credential)


class PasswordService:
    def __init__(self, *, time_cost: int, memory_kib: int, parallelism: int) -> None:
        self._hasher = PasswordHasher(
            time_cost=time_cost, memory_cost=memory_kib, parallelism=parallelism
        )
        self._dummy_hash = self._hasher.hash(_DUMMY_PASSWORD)

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, stored_hash: str | None, password: str) -> bool:
        """True only for the right password. ``None`` (no such account) is always False."""
        candidate = stored_hash if stored_hash is not None else self._dummy_hash
        try:
            matched = self._hasher.verify(candidate, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
        return matched and stored_hash is not None

    def needs_rehash(self, stored_hash: str) -> bool:
        return self._hasher.check_needs_rehash(stored_hash)
