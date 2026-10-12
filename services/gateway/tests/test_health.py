import httpx2

from tests.conftest import GatewayFactory, upstream_ok


def test_live(gateway: GatewayFactory) -> None:
    response = gateway(upstream_ok).get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"service": "gateway", "status": "ok"}


def test_ready_when_the_upstream_is_ready(gateway: GatewayFactory) -> None:
    response = gateway(upstream_ok).get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "service": "gateway",
        "status": "ok",
        "checks": {"dev_upstream": "ok"},
    }


def test_not_ready_when_the_upstream_is_unreachable(gateway: GatewayFactory) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    response = gateway(handler).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "service": "gateway",
        "status": "unavailable",
        "checks": {"dev_upstream": "failed"},
    }


def test_not_ready_when_the_upstream_reports_unhealthy(gateway: GatewayFactory) -> None:
    response = gateway(lambda _request: httpx2.Response(503)).get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"dev_upstream": "failed"}


def test_ready_reports_no_upstream_check_when_the_pass_through_is_off(
    gateway: GatewayFactory,
) -> None:
    response = gateway(upstream_ok, app_env="production").get("/health/ready")

    assert response.status_code == 200
    assert response.json()["checks"] == {}
