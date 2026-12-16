"""Admin API compatibility and error-path integration tests."""

from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.config import Settings
from gatex.main import create_app
from gatex.models.domain import ConfigSnapshot, Service, Upstream

ADMIN_TOKEN = "compatibility-test-admin"
KEY_PEPPER = "compatibility-test-pepper"

HEADERS = {
    "X-Admin-Token": ADMIN_TOKEN,
}


@pytest_asyncio.fixture
async def gateway():
    settings = Settings(
        database_enabled=False,
        admin_token=ADMIN_TOKEN,
        key_pepper=KEY_PEPPER,
        allowed_upstream_hosts="localhost,127.0.0.1",
    )

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test-gateway",
    ) as client:
        yield app, client


@pytest_asyncio.fixture
async def service(gateway):
    _, client = gateway

    response = await client.post(
        "/admin/services",
        headers=HEADERS,
        json={
            "name": "compatibility-service",
            "description": "Original description",
            "enabled": True,
        },
    )

    assert response.status_code == 201

    return response.json()


async def test_create_service_response(gateway):
    _, client = gateway

    response = await client.post(
        "/admin/services",
        headers=HEADERS,
        json={
            "name": "new-service",
            "description": "New description",
            "enabled": False,
        },
    )

    assert response.status_code == 201

    result = response.json()

    assert result["id"].startswith("svc_")
    assert result["name"] == "new-service"
    assert result["description"] == "New description"
    assert result["enabled"] is False
    assert "created_at" in result


async def test_duplicate_service_conflict(gateway, service):
    app, client = gateway

    version = app.state.store.snapshot().version

    response = await client.post(
        "/admin/services",
        headers=HEADERS,
        json={"name": service["name"]},
    )

    assert response.status_code == 409
    assert app.state.store.snapshot().version == version


async def test_list_services_response(gateway, service):
    _, client = gateway

    response = await client.get(
        "/admin/services",
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json() == [service]


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "renamed-service"},
        {"description": "Updated description"},
        {"enabled": False},
        {"enabled": True},
        {"description": ""},
        {
            "name": "updated-service",
            "description": "Updated",
            "enabled": False,
        },
        {},
    ],
)
async def test_service_partial_update(
    gateway,
    service,
    changes,
):
    _, client = gateway

    response = await client.patch(
        f"/admin/services/{service['id']}",
        headers=HEADERS,
        json=changes,
    )

    assert response.status_code == 200

    expected = {**service, **changes}

    assert response.json() == expected


async def test_update_missing_service(gateway):
    _, client = gateway

    response = await client.patch(
        "/admin/services/svc_missing",
        headers=HEADERS,
        json={"enabled": False},
    )

    assert response.status_code == 404


async def test_update_duplicate_service_name(gateway, service):
    app, client = gateway

    other = app.state.store.create_service("another-service")
    version = app.state.store.snapshot().version

    response = await client.patch(
        f"/admin/services/{service['id']}",
        headers=HEADERS,
        json={"name": other.name},
    )

    assert response.status_code == 409
    assert app.state.store.snapshot().version == version


async def test_delete_service(gateway, service):
    app, client = gateway

    response = await client.delete(
        f"/admin/services/{service['id']}",
        headers=HEADERS,
    )

    assert response.status_code == 204
    assert response.content == b""
    assert app.state.store.get_service(service["id"]) is None


async def test_delete_missing_service(gateway):
    _, client = gateway

    response = await client.delete(
        "/admin/services/svc_missing",
        headers=HEADERS,
    )

    assert response.status_code == 404


async def test_service_delete_cascades(gateway, service):
    app, client = gateway

    store = app.state.store

    route = store.create_route(
        service_id=service["id"],
        path_prefix="/api/cascade",
        methods=["GET"],
    )

    upstream = store.create_upstream(
        service_id=service["id"],
        url="http://localhost:8001",
    )

    response = await client.delete(
        f"/admin/services/{service['id']}",
        headers=HEADERS,
    )

    assert response.status_code == 204

    snapshot = store.snapshot()

    assert service["id"] not in snapshot.services
    assert route.id not in snapshot.routes
    assert upstream.id not in snapshot.upstreams


async def test_route_creation(gateway, service):
    _, client = gateway

    response = await client.post(
        "/admin/routes",
        headers=HEADERS,
        json={
            "service_id": service["id"],
            "path_prefix": "/api/example",
            "methods": ["GET", "POST"],
            "required_scope": "read",
            "rate_limit_per_minute": 250,
            "timeout_seconds": 3.0,
            "strip_prefix": True,
            "auth_required": True,
            "enabled": True,
        },
    )

    assert response.status_code == 201

    result = response.json()

    assert result["id"].startswith("rte_")
    assert result["service_id"] == service["id"]
    assert result["path_prefix"] == "/api/example"
    assert result["methods"] == ["GET", "POST"]
    assert result["required_scope"] == "read"
    assert result["rate_limit_per_minute"] == 250
    assert result["timeout_seconds"] == 3.0
    assert result["strip_prefix"] is True
    assert result["auth_required"] is True
    assert result["enabled"] is True


async def test_route_missing_service(gateway):
    _, client = gateway

    response = await client.post(
        "/admin/routes",
        headers=HEADERS,
        json={
            "service_id": "svc_missing",
            "path_prefix": "/api/missing",
            "methods": ["GET"],
        },
    )

    assert response.status_code == 400


@pytest.mark.parametrize(
    "methods",
    [
        ["GET"],
        ["GET", "POST"],
        ["ANY"],
        ["*"],
    ],
)
async def test_route_conflicts(gateway, service, methods):
    app, client = gateway

    store = app.state.store

    store.create_route(
        service_id=service["id"],
        path_prefix="/api/conflict",
        methods=["GET"],
    )

    version = store.snapshot().version

    response = await client.post(
        "/admin/routes",
        headers=HEADERS,
        json={
            "service_id": service["id"],
            "path_prefix": "/api/conflict",
            "methods": methods,
        },
    )

    assert response.status_code == 400
    assert store.snapshot().version == version


async def test_upstream_creation(gateway, service):
    _, client = gateway

    response = await client.post(
        "/admin/upstreams",
        headers=HEADERS,
        json={
            "service_id": service["id"],
            "url": "http://localhost:8001",
            "weight": 5,
            "health_path": "/ready",
            "enabled": True,
        },
    )

    assert response.status_code == 201

    result = response.json()

    assert result["id"].startswith("ups_")
    assert result["service_id"] == service["id"]
    assert result["weight"] == 5
    assert result["health_path"] == "/ready"
    assert result["enabled"] is True


async def test_upstream_missing_service(gateway):
    _, client = gateway

    response = await client.post(
        "/admin/upstreams",
        headers=HEADERS,
        json={
            "service_id": "svc_missing",
            "url": "http://localhost:8001",
        },
    )

    assert response.status_code == 400


@pytest.mark.parametrize(
    "url",
    [
        "http://untrusted.example",
        "https://untrusted.example",
        "ftp://localhost",
        "http://user:password@localhost",
        "http://",
    ],
)
async def test_upstream_rejects_invalid_url(
    gateway,
    service,
    url,
):
    app, client = gateway

    version = app.state.store.snapshot().version

    response = await client.post(
        "/admin/upstreams",
        headers=HEADERS,
        json={
            "service_id": service["id"],
            "url": url,
        },
    )

    assert response.status_code == 400
    assert app.state.store.snapshot().version == version


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/admin/services", {}),
        ("/admin/services", {"name": ""}),
        ("/admin/services", {"name": "x" * 101}),
        ("/admin/routes", {}),
        (
            "/admin/routes",
            {
                "service_id": "svc_test",
                "path_prefix": "invalid",
            },
        ),
        (
            "/admin/routes",
            {
                "service_id": "svc_test",
                "path_prefix": "/api/test",
                "rate_limit_per_minute": 0,
            },
        ),
        (
            "/admin/routes",
            {
                "service_id": "svc_test",
                "path_prefix": "/api/test",
                "timeout_seconds": 0,
            },
        ),
        ("/admin/upstreams", {}),
        (
            "/admin/upstreams",
            {
                "service_id": "svc_test",
                "url": "http://localhost",
                "weight": 0,
            },
        ),
        (
            "/admin/upstreams",
            {
                "service_id": "svc_test",
                "url": "http://localhost",
                "weight": 101,
            },
        ),
        ("/admin/api-keys", {}),
        ("/admin/api-keys", {"name": ""}),
        ("/admin/api-keys", {"name": "x" * 101}),
        (
            "/admin/api-keys",
            {
                "name": "client",
                "expires_at": "invalid-date",
            },
        ),
    ],
)
async def test_invalid_payload_validation(
    gateway,
    path,
    payload,
):
    app, client = gateway

    version = app.state.store.snapshot().version

    response = await client.post(
        path,
        headers=HEADERS,
        json=payload,
    )

    assert response.status_code == 422
    assert app.state.store.snapshot().version == version


@pytest.mark.parametrize(
    "method,path,payload,operation,expected_status",
    [
        (
            "POST",
            "/admin/services",
            {"name": "service"},
            "create_service",
            409,
        ),
        (
            "PATCH",
            "/admin/services/svc_test",
            {"name": "updated"},
            "update_service",
            409,
        ),
        (
            "POST",
            "/admin/routes",
            {
                "service_id": "svc_test",
                "path_prefix": "/api/test",
                "methods": ["GET"],
            },
            "create_route",
            400,
        ),
        (
            "POST",
            "/admin/upstreams",
            {
                "service_id": "svc_test",
                "url": "http://localhost",
            },
            "create_upstream",
            400,
        ),
        (
            "POST",
            "/admin/api-keys",
            {"name": "client"},
            "create_api_key",
            400,
        ),
    ],
)
async def test_backend_validation_error_mapping(
    gateway,
    method,
    path,
    payload,
    operation,
    expected_status,
):
    app, client = gateway

    backend = AsyncMock()

    operation_mock = getattr(backend, operation)
    operation_mock.side_effect = ValueError(
        "Simulated validation failure",
    )

    app.state.configuration_backend = backend

    response = await client.request(
        method,
        path,
        headers=HEADERS,
        json=payload,
    )

    assert response.status_code == expected_status

    assert response.json()["detail"] == "Invalid configuration input or conflict"
    assert "Simulated validation failure" not in response.text

    operation_mock.assert_awaited_once()


@pytest.mark.parametrize(
    "publication_state,expected_status",
    [
        ("published", 201),
        ("missing", 503),
        ("unavailable", 503),
    ],
)
async def test_upstream_runtime_publication(
    gateway,
    publication_state,
    expected_status,
):
    app, client = gateway

    runtime = RuntimeConfigurationStore(KEY_PEPPER)

    service = Service(
        id="svc_runtime",
        name="runtime-service",
    )

    upstream = Upstream(
        id="ups_runtime",
        service_id=service.id,
        url="http://localhost:8001",
        healthy=True,
    )

    snapshot = ConfigSnapshot(
        version=2,
        services={service.id: service},
        upstreams=({upstream.id: upstream} if publication_state == "published" else {}),
    )

    runtime.publish_snapshot(snapshot)

    if publication_state == "unavailable":
        runtime.mark_unavailable()

    backend = AsyncMock()
    backend.create_upstream.return_value = upstream

    app.state.store = runtime
    app.state.configuration_backend = backend

    response = await client.post(
        "/admin/upstreams",
        headers=HEADERS,
        json={
            "service_id": service.id,
            "url": upstream.url,
        },
    )

    assert response.status_code == expected_status

    backend.create_upstream.assert_awaited_once()

    if publication_state == "published":
        result = response.json()

        assert result["id"] == upstream.id
        assert result["healthy"] is False

    else:
        assert upstream.url not in response.text
        assert KEY_PEPPER not in response.text
