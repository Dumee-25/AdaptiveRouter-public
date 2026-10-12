import pytest

from app.errors import ErrorCode, GatewayError
from app.request_validation.aliases import AliasKind, ResolvedModel, resolve_model
from tests.conftest import make_catalog, make_deployment

CLASSES = ("general", "classify", "summarize")
OTHER = make_deployment("other")
CATALOG = make_catalog(OTHER)


def resolve(
    model: str, header: str | None = None, classes: tuple[str, ...] = CLASSES
) -> ResolvedModel:
    return resolve_model(
        model, header_task_class=header, project_task_classes=classes, catalog=CATALOG
    )


def code_of(model: str, header: str | None = None) -> ErrorCode:
    with pytest.raises(GatewayError) as info:
        resolve(model, header)
    return info.value.code


def test_auto_is_the_general_class_on_the_default_deployment() -> None:
    resolved = resolve("tenax/auto")

    assert resolved.kind is AliasKind.AUTO
    assert resolved.task_class == "general"
    assert resolved.deployment is CATALOG.default


def test_the_header_sets_the_class_for_auto() -> None:
    assert resolve("tenax/auto", "classify").task_class == "classify"


def test_a_task_class_in_the_model_name_declares_the_class() -> None:
    resolved = resolve("tenax/classify")

    assert resolved.kind is AliasKind.TASK_CLASS
    assert resolved.task_class == "classify"
    assert resolved.deployment is CATALOG.default


def test_general_is_always_a_valid_class_even_if_unlisted() -> None:
    assert resolve("tenax/general", classes=()).task_class == "general"


def test_a_header_that_agrees_with_the_name_is_fine() -> None:
    assert resolve("tenax/classify", "classify").task_class == "classify"


def test_a_header_that_disagrees_with_the_name_is_rejected() -> None:
    assert code_of("tenax/classify", "summarize") is ErrorCode.INVALID_REQUEST


@pytest.mark.parametrize("model", ["tenax/extract", "tenax/", "tenax/AUTO", "tenax/classify/x"])
def test_an_unknown_class_in_the_name_is_an_unknown_alias_never_general(model: str) -> None:
    assert code_of(model) is ErrorCode.UNKNOWN_MODEL_ALIAS


@pytest.mark.parametrize("header", ["extract", "Classify", "bad class", "x" * 40, "../etc"])
def test_an_unknown_header_class_is_rejected_never_general(header: str) -> None:
    with pytest.raises(GatewayError) as info:
        resolve("tenax/auto", header)

    assert info.value.code is ErrorCode.INVALID_REQUEST
    assert header not in info.value.message  # the header value is not echoed


def test_an_explicit_alias_selects_its_own_deployment() -> None:
    resolved = resolve("other")

    assert resolved.kind is AliasKind.EXPLICIT
    assert resolved.deployment is OTHER
    assert resolved.task_class == "general"


def test_an_explicit_alias_can_carry_a_task_class() -> None:
    assert resolve("other", "summarize").task_class == "summarize"


@pytest.mark.parametrize("model", ["gpt-4o", "unknown", "OTHER", "", "tenax"])
def test_unknown_aliases_are_rejected(model: str) -> None:
    assert code_of(model) is ErrorCode.UNKNOWN_MODEL_ALIAS
