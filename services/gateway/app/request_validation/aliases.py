"""Model alias and task class resolution (SPEC.md section 5.4).

``model`` is one of:

- ``tenax/auto``: let Tenax choose; the task class is ``general`` unless the
  ``x-tenax-task-class`` header says otherwise.
- ``tenax/<task-class>``: the same, with the class in the name. The class must
  be on the project's whitelist.
- an explicit alias from the deployment catalog: restricts the request to that
  alias' deployment. The policy's constraints still apply to it.

Resolving the name never picks a deployment for ``auto`` or a task class: that
is the router's job, under the policy in force.

An unknown task class is rejected, never treated as ``general``. (SPEC.md
section 18.1 says a class "falls back to general only as documented", but
nothing documents a fallback, and section 5.4 says unknown is an error.)
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum

from app.catalog import Catalog
from app.errors import ErrorCode, GatewayError
from app.providers.base import Deployment

TENAX_PREFIX = "tenax/"
AUTO = "auto"
DEFAULT_TASK_CLASS = "general"
TASK_CLASS_HEADER = "x-tenax-task-class"
_TASK_CLASS_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class AliasKind(StrEnum):
    AUTO = "auto"
    TASK_CLASS = "task_class"
    EXPLICIT = "explicit"


@dataclass(frozen=True, slots=True)
class ParsedModel:
    """What the model name and header say, before any catalog is consulted."""

    requested: str
    kind: AliasKind
    task_class: str
    # The alias named, for an explicit request.
    alias: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    requested: str
    kind: AliasKind
    task_class: str
    # Set only for an explicit alias. For auto and task-class names the router chooses.
    deployment: Deployment | None = None


def allowed_task_classes(project_classes: Collection[str]) -> frozenset[str]:
    """The project's whitelist. ``general`` is always valid: it is the default."""
    return frozenset(project_classes) | {DEFAULT_TASK_CLASS}


def _unknown_alias() -> GatewayError:
    return GatewayError(
        ErrorCode.UNKNOWN_MODEL_ALIAS,
        "Unknown model alias. Use tenax/auto, tenax/<task-class>, or an alias from GET /v1/models.",
    )


def parse_model(
    model: str, *, header_task_class: str | None, project_task_classes: Collection[str]
) -> ParsedModel:
    """Validate the model name and task class header. Needs no catalog.

    The task class is needed to read the routing evidence, and the evidence is read
    together with the catalog, so the name is checked first and an explicit alias is
    looked up afterwards (``bind_alias``).
    """
    allowed = allowed_task_classes(project_task_classes)

    header_class: str | None = None
    if header_task_class is not None:
        candidate = header_task_class.strip()
        if _TASK_CLASS_PATTERN.fullmatch(candidate) is None or candidate not in allowed:
            raise GatewayError(
                ErrorCode.INVALID_REQUEST,
                f"The {TASK_CLASS_HEADER} header is not a task class of this project.",
            )
        header_class = candidate

    if model.startswith(TENAX_PREFIX):
        name = model.removeprefix(TENAX_PREFIX)
        if name == AUTO:
            return ParsedModel(model, AliasKind.AUTO, header_class or DEFAULT_TASK_CLASS)
        if name not in allowed:
            raise _unknown_alias()
        if header_class is not None and header_class != name:
            raise GatewayError(
                ErrorCode.INVALID_REQUEST,
                f"The {TASK_CLASS_HEADER} header conflicts with the task class in the model name.",
            )
        return ParsedModel(model, AliasKind.TASK_CLASS, name)

    return ParsedModel(model, AliasKind.EXPLICIT, header_class or DEFAULT_TASK_CLASS, alias=model)


def bind_alias(parsed: ParsedModel, catalog: Catalog) -> ResolvedModel:
    """Resolve an explicit alias against the project's catalog. Unknown is a 404."""
    if parsed.kind is not AliasKind.EXPLICIT:
        return ResolvedModel(parsed.requested, parsed.kind, parsed.task_class)
    deployment = catalog.get(parsed.alias or "")
    if deployment is None:
        raise _unknown_alias()
    return ResolvedModel(parsed.requested, parsed.kind, parsed.task_class, deployment)


def resolve_model(
    model: str,
    *,
    header_task_class: str | None,
    project_task_classes: Collection[str],
    catalog: Catalog,
) -> ResolvedModel:
    return bind_alias(
        parse_model(
            model,
            header_task_class=header_task_class,
            project_task_classes=project_task_classes,
        ),
        catalog,
    )
