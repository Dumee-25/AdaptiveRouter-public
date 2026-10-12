"""Drive a running Tenax stack with the official OpenAI Python SDK.

SPEC.md section 19, Phase 1: "official-style SDK client can use Tenax base URL".
Run by ``smoke.py`` with the gateway's locked environment (which has ``openai``)::

    TENAX_API_KEY=... uv run --project services/gateway python scripts/sdk_check.py \\
        --base-url http://127.0.0.1:18080/v1

``max_retries=0`` so a failure is seen rather than retried away. Exits 0 only if
every check passes.
"""

import argparse
import os
import sys
from collections.abc import Callable
from typing import Any

import openai

FIXED_CONTENT = "This is a deterministic response from mock-llm."
MESSAGES: list[Any] = [{"role": "user", "content": "Say hello."}]


class Failed(Exception):
    pass


def expect(condition: object, detail: object) -> None:
    if not condition:
        raise Failed(str(detail))


def run_checks(base_url: str, api_key: str) -> list[str]:
    client = openai.OpenAI(base_url=base_url, api_key=api_key, max_retries=0, timeout=30)
    failures: list[str] = []

    def check(name: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except (Failed, openai.OpenAIError, OSError) as exc:
            print(f"  FAIL  sdk: {name}\n        {type(exc).__name__}: {exc}")
            failures.append(name)
        else:
            print(f"  ok    sdk: {name}")

    def models() -> None:
        ids = {model.id for model in client.models.list().data}
        expect({"tenax/auto", "tenax/classify", "mock-ok"} <= ids, sorted(ids))

    def completion() -> None:
        result = client.chat.completions.create(model="tenax/auto", messages=MESSAGES)
        expect(result.choices[0].message.content == FIXED_CONTENT, result.choices[0].message)
        expect(result.usage is not None and result.usage.total_tokens == 20, result.usage)

    def task_class_in_the_model_name() -> None:
        result = client.chat.completions.create(model="tenax/classify", messages=MESSAGES)
        expect(result.choices[0].message.content == FIXED_CONTENT, result)

    def streaming() -> None:
        stream = client.chat.completions.create(
            model="tenax/auto",
            messages=MESSAGES,
            stream=True,
            stream_options={"include_usage": True},
        )
        chunks = list(stream)
        text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
        expect(text == FIXED_CONTENT, text)
        expect(chunks[-1].usage is not None, "no usage chunk")

    def bad_key() -> None:
        wrong = openai.OpenAI(
            base_url=base_url, api_key="tx_test_" + "z" * 40, max_retries=0, timeout=30
        )
        try:
            wrong.chat.completions.create(model="tenax/auto", messages=MESSAGES)
        except openai.AuthenticationError:
            return
        raise Failed("a wrong key was accepted")

    def unknown_model() -> None:
        try:
            client.chat.completions.create(model="gpt-4o", messages=MESSAGES)
        except openai.NotFoundError:
            return
        raise Failed("an unknown model was accepted")

    def unsupported_parameter() -> None:
        try:
            client.chat.completions.create(
                model="tenax/auto",
                messages=MESSAGES,
                tools=[{"type": "function", "function": {"name": "f", "parameters": {}}}],
            )
        except openai.BadRequestError as exc:
            expect("tools" in str(exc), exc)
            return
        raise Failed("an unsupported parameter was accepted")

    def upstream_outage() -> None:
        try:
            client.chat.completions.create(model="mock-503", messages=MESSAGES)
        except openai.InternalServerError:
            return
        raise Failed("an upstream 503 was not reported")

    def interrupted_stream() -> None:
        received: list[str] = []
        try:
            stream = client.chat.completions.create(
                model="mock-stream-interrupt", messages=MESSAGES, stream=True
            )
            for chunk in stream:
                received.append(chunk.choices[0].delta.content or "")
        except openai.APIError as exc:
            expect(received, "the error arrived before any content")
            expect("interrupted" in str(exc).lower(), exc)
            return
        raise Failed("a truncated stream ended quietly")

    check("list models", models)
    check("chat completion", completion)
    check("tenax/<task-class> model name", task_class_in_the_model_name)
    check("streaming with usage", streaming)
    check("a wrong key raises AuthenticationError", bad_key)
    check("an unknown model raises NotFoundError", unknown_model)
    check("an unsupported parameter raises BadRequestError", unsupported_parameter)
    check("an upstream outage raises a server error", upstream_outage)
    check("a truncated stream raises instead of ending quietly", interrupted_stream)
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", required=True)
    args = parser.parse_args()
    api_key = os.environ.get("TENAX_API_KEY")
    if not api_key:
        print("error: set TENAX_API_KEY", file=sys.stderr)
        return 2
    failures = run_checks(args.base_url, api_key)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
