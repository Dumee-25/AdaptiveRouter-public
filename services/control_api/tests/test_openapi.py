"""The checked-in OpenAPI document must match what the code generates.

If this fails after an intentional API change, regenerate the baseline with
``uv run scripts/tasks.py openapi`` and commit it with the change.
"""

from pathlib import Path

from app.openapi_export import render

BASELINE = (
    Path(__file__).resolve().parents[3]
    / "packages"
    / "schemas"
    / "openapi"
    / "control-api.openapi.json"
)


def test_openapi_baseline_has_not_drifted() -> None:
    assert BASELINE.is_file(), f"missing baseline {BASELINE}; run: uv run scripts/tasks.py openapi"
    expected = BASELINE.read_text(encoding="utf-8")
    assert render() == expected, (
        "The control API OpenAPI document changed. If intended, run "
        "`uv run scripts/tasks.py openapi` and commit the result."
    )
