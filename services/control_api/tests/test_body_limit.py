"""Oversized bodies are refused before they are parsed, as the contract's error."""

from collections.abc import Iterator

from app.body_limit import MAX_REQUEST_BYTES
from tests.conftest import Actor, ActorFactory, error_of


def test_a_declared_oversize_body_is_a_413_envelope(people: ActorFactory) -> None:
    visitor: Actor = people.anonymous()
    padding = "x" * (MAX_REQUEST_BYTES + 1)

    response = visitor.post("/api/v1/auth/login", {"email": "a@b.example", "password": padding})

    error = error_of(response, 413, "INVALID_REQUEST")
    assert str(MAX_REQUEST_BYTES) in error["message"]
    assert "xxxx" not in response.text  # never echoes the body


def test_a_body_that_grows_past_the_limit_while_streaming_is_refused(people: ActorFactory) -> None:
    visitor = people.anonymous()

    def chunks() -> Iterator[bytes]:
        yield b'{"email": "a@b.example", "password": "'
        for _ in range(3):
            yield b"y" * (MAX_REQUEST_BYTES // 2)  # no Content-Length: chunked
        yield b'"}'

    response = visitor.client.post(
        "/api/v1/auth/login", content=chunks(), headers={"content-type": "application/json"}
    )

    error_of(response, 413, "INVALID_REQUEST")


def test_an_ordinary_body_is_untouched(people: ActorFactory) -> None:
    visitor = people.anonymous()

    response = visitor.post("/api/v1/auth/login", {"email": "a@b.example", "password": "short"})

    assert response.status_code == 401  # reached the handler: just the wrong credentials
