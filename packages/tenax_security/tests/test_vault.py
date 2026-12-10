import json

import pytest

from tenax_security.vault import (
    DEV_KEY_ID,
    MAX_SECRET_BYTES,
    CredentialOpener,
    CredentialSealer,
    VaultError,
    decode_key,
    derive_dev_keypair,
    encode_key,
    generate_keypair,
    opener_from_config,
    parse_key_map,
    public_key_of,
    sealer_from_config,
)

CONTEXT = "org-1:provider-1"
SECRET = "sk-test-1234567890abcdef"


@pytest.fixture
def pair() -> tuple[CredentialSealer, CredentialOpener]:
    private, public = generate_keypair()
    return CredentialSealer({"k1": public}, "k1"), CredentialOpener({"k1": private})


def test_a_sealed_credential_opens_with_the_private_key(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, opener = pair

    blob = sealer.seal(SECRET, context=CONTEXT)

    assert opener.open(blob, context=CONTEXT) == SECRET


def test_the_blob_does_not_contain_the_credential(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, _ = pair

    blob = sealer.seal(SECRET, context=CONTEXT)

    assert SECRET.encode() not in blob
    assert SECRET[4:12].encode() not in blob


def test_sealing_twice_gives_different_blobs(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, opener = pair

    first = sealer.seal(SECRET, context=CONTEXT)
    second = sealer.seal(SECRET, context=CONTEXT)

    assert first != second
    assert opener.open(first, context=CONTEXT) == opener.open(second, context=CONTEXT) == SECRET


def test_a_blob_is_bound_to_the_row_it_was_sealed_for(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, opener = pair
    blob = sealer.seal(SECRET, context="org-1:provider-1")

    # copied to another provider account, or another organization's row
    with pytest.raises(VaultError):
        opener.open(blob, context="org-1:provider-2")
    with pytest.raises(VaultError):
        opener.open(blob, context="org-2:provider-1")


def test_any_change_to_the_blob_is_detected(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, opener = pair
    blob = sealer.seal(SECRET, context=CONTEXT)

    for position in range(len(blob)):
        tampered = bytearray(blob)
        tampered[position] ^= 0x01
        with pytest.raises(VaultError):
            opener.open(bytes(tampered), context=CONTEXT)


@pytest.mark.parametrize("blob", [b"", b"TXV1", b"TXV1\x02k1", b"nonsense" * 20, b"\x00" * 100])
def test_garbage_is_refused_uniformly(
    pair: tuple[CredentialSealer, CredentialOpener], blob: bytes
) -> None:
    _, opener = pair

    with pytest.raises(VaultError, match="could not be opened"):
        opener.open(blob, context=CONTEXT)


def test_another_gateways_key_cannot_open_it(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, _ = pair
    stranger = CredentialOpener({"k1": generate_keypair()[0]})

    with pytest.raises(VaultError):
        stranger.open(sealer.seal(SECRET, context=CONTEXT), context=CONTEXT)


def test_rotation_keeps_old_blobs_readable() -> None:
    old_private, old_public = generate_keypair()
    new_private, new_public = generate_keypair()
    old_blob = CredentialSealer({"2026-01": old_public}, "2026-01").seal(SECRET, context=CONTEXT)
    new_blob = CredentialSealer({"2026-01": old_public, "2026-07": new_public}, "2026-07").seal(
        SECRET, context=CONTEXT
    )
    gateway = CredentialOpener({"2026-01": old_private, "2026-07": new_private})

    assert gateway.open(old_blob, context=CONTEXT) == SECRET
    assert gateway.open(new_blob, context=CONTEXT) == SECRET
    assert gateway.key_id_of(old_blob) == "2026-01"
    assert gateway.key_id_of(new_blob) == "2026-07"
    assert gateway.key_id_of(b"junk") is None


def test_the_control_plane_side_has_no_way_to_open() -> None:
    _, public = generate_keypair()
    sealer = CredentialSealer({"k1": public}, "k1")

    assert not hasattr(sealer, "open")
    assert not hasattr(sealer, "private_keys")


def test_the_opener_does_not_print_its_keys() -> None:
    private, _ = generate_keypair()
    opener = CredentialOpener({"k1": private})

    assert encode_key(private) not in repr(opener)
    assert "k1" in repr(opener)


@pytest.mark.parametrize("secret", ["", "x" * (MAX_SECRET_BYTES + 1)])
def test_secrets_outside_the_size_bounds_are_refused(
    pair: tuple[CredentialSealer, CredentialOpener], secret: str
) -> None:
    sealer, _ = pair

    with pytest.raises(VaultError, match="1 to"):
        sealer.seal(secret, context=CONTEXT)


def test_unicode_and_the_largest_secret_round_trip(
    pair: tuple[CredentialSealer, CredentialOpener],
) -> None:
    sealer, opener = pair

    for secret in ("clé-secrète-日本語", "k" * MAX_SECRET_BYTES):
        assert opener.open(sealer.seal(secret, context=CONTEXT), context=CONTEXT) == secret


def test_the_active_key_must_exist() -> None:
    _, public = generate_keypair()

    with pytest.raises(VaultError, match="active"):
        CredentialSealer({"k1": public}, "k2")


# --- key material and configuration ---------------------------------------------------------


def test_keys_round_trip_through_their_text_form() -> None:
    private, public = generate_keypair()

    assert decode_key(encode_key(private)) == private
    assert public_key_of(private) == public
    assert len(private) == len(public) == 32


@pytest.mark.parametrize("text", ["", "not base64!!", encode_key(b"short"), "A" * 80])
def test_malformed_keys_are_refused(text: str) -> None:
    with pytest.raises(VaultError):
        decode_key(text)


def test_the_development_keypair_is_deterministic_and_secret_dependent() -> None:
    assert derive_dev_keypair("one") == derive_dev_keypair("one")
    assert derive_dev_keypair("one") != derive_dev_keypair("two")
    private, public = derive_dev_keypair("one")
    assert public_key_of(private) == public


def test_both_services_derive_the_same_development_pair() -> None:
    sealer = sealer_from_config(
        public_keys_json=None, active_key_id=None, dev_secret="placeholder", allow_dev_key=True
    )
    opener = opener_from_config(
        private_keys_json=None, dev_secret="placeholder", allow_dev_key=True
    )

    blob = sealer.seal(SECRET, context=CONTEXT)

    assert sealer.active_key_id == DEV_KEY_ID
    assert opener.open(blob, context=CONTEXT) == SECRET


def test_the_development_placeholder_is_refused_outside_development() -> None:
    with pytest.raises(VaultError, match="development placeholder"):
        sealer_from_config(
            public_keys_json=None, active_key_id=None, dev_secret="placeholder", allow_dev_key=False
        )
    with pytest.raises(VaultError, match="development placeholder"):
        opener_from_config(private_keys_json=None, dev_secret="placeholder", allow_dev_key=False)


def test_the_placeholder_is_refused_even_next_to_real_keys_outside_development() -> None:
    private, public = generate_keypair()

    with pytest.raises(VaultError, match="development placeholder"):
        sealer_from_config(
            public_keys_json=json.dumps({"k1": encode_key(public)}),
            active_key_id="k1",
            dev_secret="placeholder",
            allow_dev_key=False,
        )
    with pytest.raises(VaultError, match="development placeholder"):
        opener_from_config(
            private_keys_json=json.dumps({"k1": encode_key(private)}),
            dev_secret="placeholder",
            allow_dev_key=False,
        )


def test_real_keys_work_anywhere_and_missing_keys_fail_fast() -> None:
    private, public = generate_keypair()
    sealer = sealer_from_config(
        public_keys_json=json.dumps({"prod-1": encode_key(public)}),
        active_key_id=None,  # a single key is the active one
        dev_secret=None,
        allow_dev_key=False,
    )
    opener = opener_from_config(
        private_keys_json=json.dumps({"prod-1": encode_key(private)}),
        dev_secret=None,
        allow_dev_key=False,
    )

    assert opener.open(sealer.seal(SECRET, context=CONTEXT), context=CONTEXT) == SECRET

    with pytest.raises(VaultError, match="no credential public keys"):
        sealer_from_config(
            public_keys_json=None, active_key_id=None, dev_secret=None, allow_dev_key=True
        )
    with pytest.raises(VaultError, match="no credential private keys"):
        opener_from_config(private_keys_json=None, dev_secret=None, allow_dev_key=True)


def test_several_public_keys_need_a_named_active_one() -> None:
    _, a = generate_keypair()
    _, b = generate_keypair()
    keys = json.dumps({"a": encode_key(a), "b": encode_key(b)})

    with pytest.raises(VaultError, match="active"):
        sealer_from_config(
            public_keys_json=keys, active_key_id=None, dev_secret=None, allow_dev_key=False
        )
    assert (
        sealer_from_config(
            public_keys_json=keys, active_key_id="b", dev_secret=None, allow_dev_key=False
        ).active_key_id
        == "b"
    )


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        "{}",
        json.dumps({"Bad Id": encode_key(b"\x01" * 32)}),
        json.dumps({"k1": 7}),
        json.dumps({"k1": encode_key(b"\x01" * 8)}),
    ],
)
def test_malformed_key_maps_are_refused(text: str) -> None:
    with pytest.raises(VaultError):
        parse_key_map(text, what="keys")
