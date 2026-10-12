from collections.abc import Iterator

from tests.conftest import AUTH, VALID_REQUEST, GatewayFactory, UpstreamLog, upstream_ok

PATH = "/v1/chat/completions"
LIMIT = 2048


def test_a_body_over_the_limit_is_refused_before_it_is_read(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, max_request_body_bytes=LIMIT)
    body = {**VALID_REQUEST, "messages": [{"role": "user", "content": "x" * (LIMIT * 2)}]}

    response = client.post(PATH, json=body, headers=AUTH)

    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "INVALID_REQUEST"
    assert str(LIMIT) in error["message"]
    assert error["request_id"] == response.headers["x-tenax-request-id"]
    assert upstream.requests == []


def test_a_chunked_body_that_grows_past_the_limit_is_refused(gateway: GatewayFactory) -> None:
    # No Content-Length: the size is only known by counting what arrives.
    upstream = UpstreamLog(upstream_ok)
    client = gateway(upstream, max_request_body_bytes=LIMIT)

    def pieces() -> Iterator[bytes]:
        yield b'{"model":"tenax/auto","messages":[{"role":"user","content":"'
        for _ in range(10):
            yield b"x" * 512
        yield b'"}]}'

    response = client.post(
        PATH, content=pieces(), headers={**AUTH, "content-type": "application/json"}
    )

    assert response.status_code == 413
    assert upstream.requests == []


def test_a_body_under_the_limit_is_fine(gateway: GatewayFactory) -> None:
    client = gateway(max_request_body_bytes=LIMIT)

    response = client.post(PATH, json=VALID_REQUEST, headers=AUTH)

    assert response.status_code == 200


def test_the_limit_applies_before_authentication(gateway: GatewayFactory) -> None:
    client = gateway(max_request_body_bytes=LIMIT)

    response = client.post(PATH, content=b"x" * (LIMIT * 2))  # no key

    assert response.status_code == 413
