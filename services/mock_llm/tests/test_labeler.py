"""The labeler scenarios Tenax Lab's evaluation runs score against."""

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.scenarios import LABELS, label_for, noisy_label_for

client = TestClient(app)


def ask(model: str, text: str, **extra: object) -> dict[str, object]:
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": "Answer with one label."},
                {"role": "user", "content": text},
            ],
            **extra,
        },
    )
    assert response.status_code == 200
    body: dict[str, object] = response.json()
    return body


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("I was charged twice on my invoice", "billing"),
        ("I cannot log in, my password reset never arrives", "account"),
        ("The app shows an error and then crashes", "technical"),
        ("Do you have an office in Lisbon?", "other"),
        ("Refund please, and also the API is broken", "billing"),  # first rule wins
    ],
)
def test_the_labeler_follows_its_keyword_rule(text: str, label: str) -> None:
    body = ask("mock-labeler", text)

    choices = body["choices"]
    assert isinstance(choices, list)
    assert choices[0]["message"]["content"] == label
    assert body["model"] == "mock-labeler"


def test_the_labeler_reports_usage_from_the_message_length() -> None:
    body = ask("mock-labeler", "x" * 79)

    # "Answer with one label." is 22 chars: (22 + 79) / 4 rounds up to 26.
    assert body["usage"] == {"prompt_tokens": 26, "completion_tokens": 1, "total_tokens": 27}


def test_the_noisy_labeler_is_wrong_exactly_where_its_hash_says() -> None:
    texts = [f"ticket {n}: my invoice is wrong" for n in range(200)]

    wrong = [text for text in texts if noisy_label_for(text) != label_for(text)]

    expected = [text for text in texts if hashlib.sha256(text.encode()).digest()[0] % 4 == 0]
    assert wrong == expected
    assert 20 < len(wrong) < 80  # about a quarter, and stable from run to run
    for text in wrong:
        assert noisy_label_for(text) == LABELS[(LABELS.index("billing") + 1) % len(LABELS)]


def test_the_noisy_labeler_answers_through_the_api() -> None:
    text = next(
        f"ticket {n}: my invoice is wrong"
        for n in range(100)
        if noisy_label_for(f"ticket {n}: my invoice is wrong") != "billing"
    )

    body = ask("mock-labeler-noisy", text)

    choices = body["choices"]
    assert isinstance(choices, list)
    assert choices[0]["message"]["content"] == "account"


def test_the_labeler_streams_its_label() -> None:
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "mock-labeler",
            "messages": [{"role": "user", "content": "refund"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
    )

    events = [
        line.removeprefix("data: ")
        for line in response.text.split("\n\n")
        if line.startswith("data: ")
    ]
    assert events[-1] == "[DONE]"
    chunks = [json.loads(event) for event in events[:-1]]
    content = "".join(
        chunk["choices"][0]["delta"].get("content", "") for chunk in chunks if chunk["choices"]
    )
    assert content == "billing"
    assert chunks[-1]["usage"] == {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
    assert {chunk["model"] for chunk in chunks} == {"mock-labeler"}


def test_content_parts_are_read_as_text() -> None:
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "mock-labeler",
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "my password expired"}]}
            ],
        },
    )

    assert response.json()["choices"][0]["message"]["content"] == "account"
