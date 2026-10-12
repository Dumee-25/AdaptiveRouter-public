import pytest

from tenax_security.virtual_keys import (
    generate_key,
    hash_key,
    is_valid_key_format,
    key_prefix,
)

DEV_KEY = "tx_test_dev_only_key_for_local_use_0000000000000000000"
# The hash the gateway and the control API both depended on before they shared this
# module. It is kept so that a change to how keys are hashed is a deliberate one.
DEV_KEY_SHA256 = "9c331f93a3dc902a007ccc0a2e0f35a646dc1f68b896b3c59c0e79fe3348dcde"


def test_hash_matches_the_historic_test_vector() -> None:
    assert hash_key(DEV_KEY) == DEV_KEY_SHA256


def test_prefix_is_short_and_not_the_whole_key() -> None:
    assert key_prefix(DEV_KEY) == "tx_test_dev_"


@pytest.mark.parametrize(
    "key",
    [DEV_KEY, "tx_live_" + "a" * 43, "tx_test_" + "A1_-" * 8],
)
def test_accepts_well_formed_keys(key: str) -> None:
    assert is_valid_key_format(key)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "sk-" + "a" * 40,
        "tx_prod_" + "a" * 40,  # environment must be live or test
        "tx_live_" + "a" * 31,  # too short to be high-entropy
        "tx_live_" + "a" * 129,
        "tx_live_" + "a" * 40 + " ",
        "tx_live_" + "a" * 20 + "!" + "a" * 20,
        " tx_live_" + "a" * 40,
        "tx_live_" + "a" * 40 + "\n",
    ],
)
def test_rejects_malformed_keys(key: str) -> None:
    assert not is_valid_key_format(key)


@pytest.mark.parametrize("environment", ["live", "test"])
def test_generated_keys_are_valid_and_unique(environment: str) -> None:
    keys = {generate_key(environment) for _ in range(50)}  # type: ignore[arg-type]

    assert len(keys) == 50
    assert all(is_valid_key_format(key) for key in keys)
    assert all(key.startswith(f"tx_{environment}_") for key in keys)
    assert all(len(key) == len(f"tx_{environment}_") + 43 for key in keys)
