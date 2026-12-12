"""Sealing Tenax Lab's evaluation data (SPEC.md section 7.8, ADR 0031).

An evaluation set's items (the prompt sent to a deployment and the answer it is
scored against) are customer content. The spec asks that they be encrypted and
stored apart from request telemetry. They are sealed with the vault's envelope
(see ``vault``), under a **separate** key set, magic and key-derivation label, so
a credential key can never open an evaluation item and the other way round:

- the control API holds only the **public** keys: an administrator can add items
  through the API, and nothing in the API can read them back;
- the Lab worker holds the **private** keys and opens an item only to send it to
  the deployment under evaluation and score the answer.

Each item is bound to its organization, evaluation set, version and position, so
a sealed item copied to another row, set or version fails to open.

::

    blob = b"TXD1" | len(key_id) | key_id | ephemeral public key (32) | nonce (12) | ciphertext+tag
"""

from collections.abc import Mapping
from dataclasses import dataclass

from tenax_security.vault import (
    DEV_KEY_ID,
    VaultError,
    derive_dev_keypair,
    open_envelope,
    parse_key_map,
    seal_envelope,
)

MAGIC = b"TXD1"
MAX_ITEM_BYTES = 64 * 1024
_LABEL = b"tenax-lab-data-v1|"
_DEV_SALT = b"tenax-dev-lab-data-keypair-v1"


def item_context(org_id: object, evaluation_set_id: object, version: int, ordinal: int) -> str:
    """What a sealed item is bound to: one position of one version of one set."""
    return f"lab-item:{org_id}:{evaluation_set_id}:{version}:{ordinal}"


def derive_dev_lab_keypair(secret: str) -> tuple[bytes, bytes]:
    """A deterministic keypair from the development placeholder, unrelated to the
    credential keypair derived from the same placeholder. Never for production."""
    return derive_dev_keypair(secret, salt=_DEV_SALT)


@dataclass(frozen=True, slots=True)
class LabDataSealer:
    """Seals evaluation items to the active public key. It cannot open them."""

    public_keys: Mapping[str, bytes]
    active_key_id: str

    def __post_init__(self) -> None:
        if self.active_key_id not in self.public_keys:
            raise VaultError("the active lab data key id is not among the public keys")

    def seal(self, plaintext: str, *, context: str) -> bytes:
        data = plaintext.encode("utf-8")
        if not data or len(data) > MAX_ITEM_BYTES:
            raise VaultError(f"an evaluation item must be 1 to {MAX_ITEM_BYTES} bytes")
        return seal_envelope(
            data,
            public_key=self.public_keys[self.active_key_id],
            key_id=self.active_key_id,
            context=context,
            magic=MAGIC,
            label=_LABEL,
        )


@dataclass(frozen=True, slots=True)
class LabDataOpener:
    """Opens evaluation items with the private keys. Only the Lab worker holds one."""

    private_keys: Mapping[str, bytes]

    def __repr__(self) -> str:  # never print key material
        return f"LabDataOpener(key_ids={sorted(self.private_keys)})"

    def open(self, blob: bytes, *, context: str) -> str:
        try:
            data = open_envelope(
                blob, self.private_keys, context=context, magic=MAGIC, label=_LABEL
            )
            return data.decode("utf-8")
        except (VaultError, ValueError):
            raise VaultError("the evaluation item could not be opened") from None


def lab_sealer_from_config(
    *,
    public_keys_json: str | None,
    active_key_id: str | None,
    dev_secret: str | None,
    allow_dev_key: bool,
) -> LabDataSealer:
    """The control API's sealer. Refuses the development placeholder outside development."""
    _check_dev_secret(dev_secret, allow_dev_key)
    if public_keys_json:
        keys = parse_key_map(public_keys_json, what="the lab data public keys")
        if active_key_id is None:
            if len(keys) != 1:
                raise VaultError("name the active lab data key id when there are several keys")
            active_key_id = next(iter(keys))
        return LabDataSealer(keys, active_key_id)
    if dev_secret:
        _, public = derive_dev_lab_keypair(dev_secret)
        return LabDataSealer({DEV_KEY_ID: public}, DEV_KEY_ID)
    raise VaultError("no lab data public keys are configured")


def lab_opener_from_config(
    *, private_keys_json: str | None, dev_secret: str | None, allow_dev_key: bool
) -> LabDataOpener:
    """The Lab worker's opener. Refuses the development placeholder outside development."""
    _check_dev_secret(dev_secret, allow_dev_key)
    if private_keys_json:
        return LabDataOpener(parse_key_map(private_keys_json, what="the lab data private keys"))
    if dev_secret:
        private, _ = derive_dev_lab_keypair(dev_secret)
        return LabDataOpener({DEV_KEY_ID: private})
    raise VaultError("no lab data private keys are configured")


def _check_dev_secret(dev_secret: str | None, allow_dev_key: bool) -> None:
    if dev_secret and not allow_dev_key:
        raise VaultError(
            "DEV_ENCRYPTION_KEY is a development placeholder and must not be set "
            "outside development"
        )
