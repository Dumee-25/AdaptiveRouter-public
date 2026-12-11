"""The credential vault: sealing provider credentials (SPEC.md section 13.2).

Provider credentials are the most sensitive thing Tenax stores, and the spec asks
that "admin APIs cannot decrypt secrets". So the two directions are split across
two kinds of key:

- the **control API holds only public keys** and can *seal* a credential when an
  administrator enters or rotates it, but has no way to read one back;
- the **gateway holds the private keys** and *opens* a credential only at the
  moment it calls the provider.

A sealed credential is an ECIES-style envelope: an ephemeral X25519 key agrees a
secret with the gateway's public key, HKDF-SHA256 turns it into an AES-256-GCM
key, and the plaintext is encrypted with the header and a caller-supplied
*context* (the organization and provider account it belongs to) as authenticated
data. A sealed blob copied to another row therefore fails to open.

::

    blob = b"TXV1" | len(key_id) | key_id | ephemeral public key (32) | nonce (12) | ciphertext+tag

Key ids make rotation possible without downtime: new credentials are sealed to
the active key, old blobs still open with the key id they carry.

Development may derive a keypair from a clearly marked placeholder
(``DEV_ENCRYPTION_KEY``); every other environment must supply real keys, and
setting the placeholder there is a startup error.
"""

import base64
import binascii
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

MAGIC = b"TXV1"
KEY_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
DEV_KEY_ID = "dev"
MAX_SECRET_BYTES = 1024
_KEY_BYTES = 32
_NONCE_BYTES = 12
_INFO = b"tenax-credential-v1|"
_DEV_SALT = b"tenax-dev-credential-keypair-v1"


class VaultError(Exception):
    """Sealing or opening failed, or the keys are not configured as required.

    Messages never contain secret or key material, and opening failures are
    deliberately uniform so they cannot be used as an oracle.
    """


def credential_context(org_id: object, provider_account_id: object) -> str:
    """What a sealed credential is bound to: it opens only for this organization and account.

    Both services use this one definition, so what the control API seals the
    gateway can open, and a blob copied to another row never will.
    """
    return f"{org_id}:{provider_account_id}"


# --- key material ---------------------------------------------------------------------


def encode_key(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_key(text: str) -> bytes:
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise VaultError("a key is not valid base64url") from exc
    if len(raw) != _KEY_BYTES:
        raise VaultError(f"a key must be {_KEY_BYTES} bytes")
    return raw


def generate_keypair() -> tuple[bytes, bytes]:
    """(private, public), each 32 raw bytes."""
    private = X25519PrivateKey.generate().private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    return private, public_key_of(private)


def public_key_of(private: bytes) -> bytes:
    key = X25519PrivateKey.from_private_bytes(private)
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def derive_dev_keypair(secret: str, *, salt: bytes = _DEV_SALT) -> tuple[bytes, bytes]:
    """A deterministic keypair from the development placeholder. Never for production.

    Each purpose passes its own salt, so one placeholder yields unrelated keypairs.
    """
    seed = HKDF(algorithm=hashes.SHA256(), length=_KEY_BYTES, salt=salt, info=b"x25519").derive(
        secret.encode("utf-8")
    )
    return seed, public_key_of(seed)


def parse_key_map(text: str, *, what: str) -> dict[str, bytes]:
    """``{"<key id>": "<base64url 32 bytes>", ...}`` as JSON."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VaultError(f"{what} is not valid JSON") from exc
    if not isinstance(raw, dict) or not raw:
        raise VaultError(f"{what} must be a non-empty JSON object of key id to key")
    keys: dict[str, bytes] = {}
    for key_id, encoded in raw.items():
        if not isinstance(key_id, str) or KEY_ID_PATTERN.fullmatch(key_id) is None:
            raise VaultError(f"{what} has an invalid key id")
        if not isinstance(encoded, str):
            raise VaultError(f"{what} has a key that is not a string")
        keys[key_id] = decode_key(encoded)
    return keys


# --- sealing and opening ---------------------------------------------------------------


def _derive_key(shared: bytes, key_id: str, ephemeral_public: bytes, label: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=None,
        info=label + key_id.encode("ascii") + b"|" + ephemeral_public,
    ).derive(shared)


def _associated_data(header: bytes, context: str) -> bytes:
    return header + b"|" + context.encode("utf-8")


@dataclass(frozen=True, slots=True)
class CredentialSealer:
    """Seals credentials to the active public key. It has no means of opening them."""

    public_keys: Mapping[str, bytes]
    active_key_id: str

    def __post_init__(self) -> None:
        if self.active_key_id not in self.public_keys:
            raise VaultError("the active credential key id is not among the public keys")

    def seal(self, plaintext: str, *, context: str) -> bytes:
        data = plaintext.encode("utf-8")
        if not data or len(data) > MAX_SECRET_BYTES:
            raise VaultError(f"a credential must be 1 to {MAX_SECRET_BYTES} bytes")
        return seal_envelope(
            data,
            public_key=self.public_keys[self.active_key_id],
            key_id=self.active_key_id,
            context=context,
            magic=MAGIC,
            label=_INFO,
        )


@dataclass(frozen=True, slots=True)
class CredentialOpener:
    """Opens credentials with the private keys. Only the gateway holds one."""

    private_keys: Mapping[str, bytes]

    def __repr__(self) -> str:  # never print key material
        return f"CredentialOpener(key_ids={sorted(self.private_keys)})"

    def key_id_of(self, blob: bytes) -> str | None:
        """The key id a blob was sealed to, without opening it (for rotation checks)."""
        try:
            return _parse(blob)[0]
        except VaultError:
            return None

    def open(self, blob: bytes, *, context: str) -> str:
        try:
            data = open_envelope(blob, self.private_keys, context=context, magic=MAGIC, label=_INFO)
            return data.decode("utf-8")
        except (VaultError, ValueError):
            raise VaultError("the credential could not be opened") from None


def seal_envelope(
    data: bytes, *, public_key: bytes, key_id: str, context: str, magic: bytes, label: bytes
) -> bytes:
    """The envelope described above, for any purpose that names its own magic and label."""
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(public_key))
    key = _derive_key(shared, key_id, ephemeral_public, label)
    header = magic + bytes([len(key_id)]) + key_id.encode("ascii") + ephemeral_public
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, data, _associated_data(header, context))
    return header + nonce + sealed


def open_envelope(
    blob: bytes,
    private_keys: Mapping[str, bytes],
    *,
    context: str,
    magic: bytes,
    label: bytes,
) -> bytes:
    """Open an envelope sealed with :func:`seal_envelope`; one uniform error for every failure."""
    try:
        key_id, ephemeral_public, nonce, sealed, header = _parse(blob, magic)
        private = private_keys[key_id]
        shared = X25519PrivateKey.from_private_bytes(private).exchange(
            X25519PublicKey.from_public_bytes(ephemeral_public)
        )
        key = _derive_key(shared, key_id, ephemeral_public, label)
        return AESGCM(key).decrypt(nonce, sealed, _associated_data(header, context))
    except (VaultError, KeyError, InvalidTag, ValueError):
        raise VaultError("the sealed value could not be opened") from None


def _parse(blob: bytes, magic: bytes = MAGIC) -> tuple[str, bytes, bytes, bytes, bytes]:
    if not blob.startswith(magic) or len(blob) < len(magic) + 1:
        raise VaultError("not a sealed credential")
    id_length = blob[len(magic)]
    position = len(magic) + 1
    end_of_header = position + id_length + _KEY_BYTES
    if id_length == 0 or len(blob) < end_of_header + _NONCE_BYTES + 16:
        raise VaultError("not a sealed credential")
    try:
        key_id = blob[position : position + id_length].decode("ascii")
    except UnicodeDecodeError as exc:
        raise VaultError("not a sealed credential") from exc
    ephemeral_public = blob[position + id_length : end_of_header]
    header = blob[:end_of_header]
    nonce = blob[end_of_header : end_of_header + _NONCE_BYTES]
    sealed = blob[end_of_header + _NONCE_BYTES :]
    return key_id, ephemeral_public, nonce, sealed, header


# --- configuration: the same rules for both services -----------------------------------


def sealer_from_config(
    *,
    public_keys_json: str | None,
    active_key_id: str | None,
    dev_secret: str | None,
    allow_dev_key: bool,
) -> CredentialSealer:
    """The control API's sealer. Refuses the development placeholder outside development."""
    _check_dev_secret(dev_secret, allow_dev_key)
    if public_keys_json:
        keys = parse_key_map(public_keys_json, what="the credential public keys")
        if active_key_id is None:
            if len(keys) != 1:
                raise VaultError("name the active credential key id when there are several keys")
            active_key_id = next(iter(keys))
        return CredentialSealer(keys, active_key_id)
    if dev_secret:
        _, public = derive_dev_keypair(dev_secret)
        return CredentialSealer({DEV_KEY_ID: public}, DEV_KEY_ID)
    raise VaultError("no credential public keys are configured")


def opener_from_config(
    *, private_keys_json: str | None, dev_secret: str | None, allow_dev_key: bool
) -> CredentialOpener:
    """The gateway's opener. Refuses the development placeholder outside development."""
    _check_dev_secret(dev_secret, allow_dev_key)
    if private_keys_json:
        return CredentialOpener(
            parse_key_map(private_keys_json, what="the credential private keys")
        )
    if dev_secret:
        private, _ = derive_dev_keypair(dev_secret)
        return CredentialOpener({DEV_KEY_ID: private})
    raise VaultError("no credential private keys are configured")


def _check_dev_secret(dev_secret: str | None, allow_dev_key: bool) -> None:
    if dev_secret and not allow_dev_key:
        raise VaultError(
            "DEV_ENCRYPTION_KEY is a development placeholder and must not be set "
            "outside development"
        )
