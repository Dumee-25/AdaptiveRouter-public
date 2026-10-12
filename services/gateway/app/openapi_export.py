"""Render the gateway's OpenAPI document exactly as it is checked in.

``python -m app.openapi_export`` prints it; ``scripts/tasks.py openapi`` writes
``packages/schemas/openapi/gateway.openapi.json`` from that output, and the
drift test compares the two.
"""

import json
import sys

from app.main import create_app
from app.settings import Settings


def render() -> str:
    # Pin the settings that shape the document, so it does not depend on the
    # developer's environment.
    app = create_app(Settings(app_env="development"))
    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    sys.stdout.buffer.write(render().encode("utf-8"))
