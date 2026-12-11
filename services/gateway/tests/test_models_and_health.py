import fakeredis
import httpx2

from app.providers.base import Capabilities
from tests.conftest import (
    AUTH,
    FakeKeyStore,
    FakeRoutingStore,
    GatewayFactory,
    UpstreamLog,
    catalog_of,
    key_record,
    make_catalog,
    make_deployment,
    upstream_ok,
)

# --- GET /v1/models ---------------------------------------------------------


def test_models_requires_a_key(gateway: GatewayFactory) -> None:
    response = gateway().get("/v1/models")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_models_lists_the_projects_aliases_in_openai_shape(gateway: GatewayFactory) -> None:
    limited = make_deployment("no-stream", capabilities=Capabilities(chat=True))
    client = gateway(catalog=make_catalog(limited))

    response = client.get("/v1/models", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    by_id = {entry["id"]: entry for entry in body["data"]}
    assert list(by_id) == [
        "tenax/auto",
        "tenax/general",
        "tenax/classify",
        "tenax/summarize",
        "mock-ok",
        "no-stream",
    ]
    for entry in body["data"]:
        assert entry["object"] == "model"
        assert isinstance(entry["created"], int)
        assert entry["owned_by"] == "tenax"
    assert by_id["tenax/auto"]["capabilities"]["streaming"] is True
    assert by_id["no-stream"]["capabilities"] == {
        "chat": True,
        "streaming": False,
        "stream_usage": False,
        "system_messages": False,
        "developer_role": False,
    }


def test_only_the_projects_task_classes_are_listed(gateway: GatewayFactory) -> None:
    store = FakeKeyStore(key_record(task_classes=("extract",)))
    client = gateway(store=store, catalog=catalog_of(make_deployment("mock-ok")))

    ids = [entry["id"] for entry in client.get("/v1/models", headers=AUTH).json()["data"]]

    assert "tenax/extract" in ids
    assert "tenax/classify" not in ids


def test_models_does_not_reveal_upstream_addresses_or_models(gateway: GatewayFactory) -> None:
    response = gateway().get("/v1/models", headers=AUTH)

    assert "upstream.test" not in response.text
    assert "upstream-model" not in response.text


# --- health -----------------------------------------------------------------


def test_live(gateway: GatewayFactory) -> None:
    response = gateway().get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"service": "gateway", "status": "ok"}


def test_ready_when_the_key_store_is_reachable(gateway: GatewayFactory) -> None:
    response = gateway().get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "service": "gateway",
        "status": "ok",
        "checks": {"database": "ok", "routing": "ok", "coordination": "ok"},
    }


def test_not_ready_when_the_key_store_is_down(
    gateway: GatewayFactory, key_store: FakeKeyStore
) -> None:
    client = gateway()
    key_store.healthy = False

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "service": "gateway",
        "status": "unavailable",
        "checks": {"database": "failed", "routing": "ok", "coordination": "ok"},
    }


def test_not_ready_when_the_routing_tables_are_not_usable(gateway: GatewayFactory) -> None:
    # A database that answers but has not been migrated to this code's schema.
    store = FakeRoutingStore(None)
    store.healthy = False
    client = gateway(routing=store)

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "ok",
        "routing": "failed",
        "coordination": "ok",
    }


def test_not_ready_when_redis_is_down(
    gateway: GatewayFactory, redis_server: fakeredis.FakeServer
) -> None:
    # Every governed request would be refused (fail closed), so the instance is not ready.
    client = gateway()
    redis_server.connected = False

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "ok",
        "routing": "ok",
        "coordination": "failed",
    }


def test_provider_trouble_does_not_make_the_gateway_unready(gateway: GatewayFactory) -> None:
    upstream = UpstreamLog(lambda request: httpx2.Response(503))
    client = gateway(upstream)

    assert client.get("/health/ready").status_code == 200
    assert upstream.requests == []  # readiness does not even call the upstream


def test_health_does_not_need_a_key(gateway: GatewayFactory) -> None:
    client = gateway(upstream_ok)

    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200


# --- errors the framework raises --------------------------------------------


def test_an_unknown_path_uses_the_error_envelope(gateway: GatewayFactory) -> None:
    response = gateway().get("/v1/nope", headers=AUTH)

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "INVALID_REQUEST"
    assert error["request_id"] == response.headers["x-tenax-request-id"]
    assert "detail" not in response.json()


def test_a_wrong_method_uses_the_envelope_and_keeps_allow(gateway: GatewayFactory) -> None:
    response = gateway().get("/v1/chat/completions", headers=AUTH)

    assert response.status_code == 405
    assert response.json()["error"]["code"] == "INVALID_REQUEST"
    assert "POST" in response.headers["allow"]
