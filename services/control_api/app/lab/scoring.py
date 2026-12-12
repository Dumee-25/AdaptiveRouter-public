"""Deterministic scoring of a completion against an expected answer (SPEC.md 7.8).

Three methods, all plain comparisons, so a result can be checked by hand:

- ``exact_match``: the answer equals the expected text after normalisation (case,
  surrounding whitespace, quotes and a trailing full stop are ignored).
- ``field_match``: the answer is a JSON object (optionally in a code fence) and each
  field of the expected object has the expected value.
- ``schema_validity``: the answer is a JSON object with every ``required`` field, and
  each field named in ``types`` has that JSON type.

No model grades another model here, and nothing a caller supplies is evaluated as
code: the expected answer is data.
"""

import json
import re
from typing import Any

SCORING_METHODS = ("exact_match", "field_match", "schema_validity")
JSON_TYPES = ("string", "number", "integer", "boolean", "array", "object", "null")

_SPACE = re.compile(r"\s+")
_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```$", re.DOTALL)


class ExpectedAnswerError(ValueError):
    """The expected answer does not fit the scoring method."""


def check_expected(method: str, expected: Any) -> None:
    if method == "exact_match":
        if not isinstance(expected, str) or not expected.strip():
            raise ExpectedAnswerError("exact_match expects a non-empty string")
        return
    if method == "field_match":
        if not isinstance(expected, dict) or not expected:
            raise ExpectedAnswerError("field_match expects a non-empty object")
        return
    if method == "schema_validity":
        if not isinstance(expected, dict) or set(expected) - {"required", "types"}:
            raise ExpectedAnswerError("schema_validity expects an object of required and types")
        required = expected.get("required", [])
        types = expected.get("types", {})
        if not isinstance(required, list) or not all(isinstance(f, str) for f in required):
            raise ExpectedAnswerError("required must be a list of field names")
        if not isinstance(types, dict) or not all(t in JSON_TYPES for t in types.values()):
            raise ExpectedAnswerError(f"types must map field names to one of {JSON_TYPES}")
        if not required and not types:
            raise ExpectedAnswerError("schema_validity needs required or types")
        return
    raise ExpectedAnswerError(f"scoring method must be one of {SCORING_METHODS}")


def normalize(text: str) -> str:
    collapsed = _SPACE.sub(" ", text).strip().strip("\"'`").strip()
    return collapsed.rstrip(".").strip().casefold()


def json_object(text: str) -> dict[str, Any] | None:
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    try:
        value = json.loads(body)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _has_type(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    return value is None


def score(method: str, expected: Any, content: str | None) -> bool:
    """Whether ``content`` passes. No content (the call failed) never passes."""
    if content is None:
        return False
    if method == "exact_match":
        return isinstance(expected, str) and normalize(content) == normalize(expected)
    answer = json_object(content)
    if answer is None or not isinstance(expected, dict):
        return False
    if method == "field_match":
        return all(field in answer and answer[field] == value for field, value in expected.items())
    if method == "schema_validity":
        required = expected.get("required", [])
        types = expected.get("types", {})
        return all(field in answer for field in required) and all(
            field in answer and _has_type(answer[field], kind) for field, kind in types.items()
        )
    return False
