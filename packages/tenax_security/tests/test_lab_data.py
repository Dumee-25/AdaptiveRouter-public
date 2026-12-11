import json

import pytest

from tenax_security.lab_data import (
    MAX_ITEM_BYTES,
    LabDataOpener,
    LabDataSealer,
    derive_dev_lab_keypair,
    item_context,
    lab_opener_from_config,
    lab_sealer_from_config,
)
from tenax_security.vault import (
    CredentialOpener,
    CredentialSealer,
    VaultError,
    derive_dev_keypair,
    encode_key,
    generate_keypair,
)

DEV = "dev-only-placeholder-for-tests-0000000000"
CONTEXT = item_context("org-1", "set-1", 3, 0)
ITEM = json.dumps({"input": "My invoice is wrong", "expected": "billing"})


@pytest.fixture
def pair() -> tuple[LabDataSealer, LabDataOpener]:
    private, public = generate_keypair()
    return LabDataSealer({"k1": public}, "k1"), LabDataOpener({"k1": private})


def test_a_sealed_item_opens_with_the_private_key(
    pair: tuple[LabDataSealer, LabDataOpener],
) -> None:
    sealer, opener = pair

    blob = sealer.seal(ITEM, context=CONTEXT)

    assert blob.startswith(b"TXD1")
    assert ITEM.encode() not in blob
    assert opener.open(blob, context=CONTEXT) == ITEM


@pytest.mark.parametrize(
    "other",
    [
        item_context("org-2", "set-1", 3, 0),
        item_context("org-1", "set-2", 3, 0),
        item_context("org-1", "set-1", 4, 0),
        item_context("org-1", "set-1", 3, 1),
    ],
)
def test_an_item_moved_to_another_set_version_or_position_does_not_open(
    pair: tuple[LabDataSealer, LabDataOpener], other: str
) -> None:
    sealer, opener = pair
    blob = sealer.seal(ITEM, context=CONTEXT)

    with pytest.raises(VaultError, match="could not be opened"):
        opener.open(blob, context=other)


def test_credential_keys_and_lab_keys_never_open_each_other() -> None:
    private, public = generate_keypair()
    lab_blob = LabDataSealer({"k1": public}, "k1").seal(ITEM, context=CONTEXT)
    credential_blob = CredentialSealer({"k1": public}, "k1").seal("sk-test", context=CONTEXT)

    with pytest.raises(VaultError):
        CredentialOpener({"k1": private}).open(lab_blob, context=CONTEXT)
    with pytest.raises(VaultError):
        LabDataOpener({"k1": private}).open(credential_blob, context=CONTEXT)


def test_the_development_keypair_differs_from_the_credential_keypair() -> None:
    assert derive_dev_lab_keypair(DEV) != derive_dev_keypair(DEV)


def test_development_configuration_round_trips() -> None:
    sealer = lab_sealer_from_config(
        public_keys_json=None, active_key_id=None, dev_secret=DEV, allow_dev_key=True
    )
    opener = lab_opener_from_config(private_keys_json=None, dev_secret=DEV, allow_dev_key=True)

    assert opener.open(sealer.seal(ITEM, context=CONTEXT), context=CONTEXT) == ITEM


def test_the_placeholder_is_refused_outside_development() -> None:
    with pytest.raises(VaultError, match="placeholder"):
        lab_sealer_from_config(
            public_keys_json=None, active_key_id=None, dev_secret=DEV, allow_dev_key=False
        )
    with pytest.raises(VaultError, match="placeholder"):
        lab_opener_from_config(private_keys_json=None, dev_secret=DEV, allow_dev_key=False)


def test_configured_keys_are_used_and_rotation_keeps_old_items_readable() -> None:
    old_private, old_public = generate_keypair()
    new_private, new_public = generate_keypair()
    old = lab_sealer_from_config(
        public_keys_json=json.dumps({"k1": encode_key(old_public)}),
        active_key_id=None,
        dev_secret=None,
        allow_dev_key=False,
    )
    new = lab_sealer_from_config(
        public_keys_json=json.dumps({"k1": encode_key(old_public), "k2": encode_key(new_public)}),
        active_key_id="k2",
        dev_secret=None,
        allow_dev_key=False,
    )
    opener = lab_opener_from_config(
        private_keys_json=json.dumps(
            {"k1": encode_key(old_private), "k2": encode_key(new_private)}
        ),
        dev_secret=None,
        allow_dev_key=False,
    )

    assert opener.open(old.seal(ITEM, context=CONTEXT), context=CONTEXT) == ITEM
    assert opener.open(new.seal(ITEM, context=CONTEXT), context=CONTEXT) == ITEM


def test_nothing_configured_is_an_error() -> None:
    with pytest.raises(VaultError, match="no lab data public keys"):
        lab_sealer_from_config(
            public_keys_json=None, active_key_id=None, dev_secret=None, allow_dev_key=True
        )
    with pytest.raises(VaultError, match="no lab data private keys"):
        lab_opener_from_config(private_keys_json=None, dev_secret=None, allow_dev_key=True)


def test_empty_and_oversized_items_are_refused(
    pair: tuple[LabDataSealer, LabDataOpener],
) -> None:
    sealer, _ = pair

    with pytest.raises(VaultError, match="evaluation item must be"):
        sealer.seal("", context=CONTEXT)
    with pytest.raises(VaultError, match="evaluation item must be"):
        sealer.seal("x" * (MAX_ITEM_BYTES + 1), context=CONTEXT)


def test_the_opener_never_prints_key_material() -> None:
    private, _ = generate_keypair()

    assert encode_key(private) not in repr(LabDataOpener({"k1": private}))
