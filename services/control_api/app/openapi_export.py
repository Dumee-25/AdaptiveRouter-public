"""Render the control API's OpenAPI document exactly as it is checked in.

``python -m app.openapi_export`` prints it; ``scripts/tasks.py openapi`` writes
``packages/schemas/openapi/control-api.openapi.json`` from that output, and the
drift test compares the two.
"""

import json
import sys

from app.main import create_app


def render() -> str:
    return json.dumps(create_app().openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    sys.stdout.buffer.write(render().encode("utf-8"))
