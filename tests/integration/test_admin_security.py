"""Integration tests for administrative authentication and backend safety."""

from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from gatex.admin.backend import InMemoryConfigurationBackend
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.config import Settings
from gatex.main import create_app
from gatex.models.domain import ConfigSnapshot, Service, Upstream

ADMIN_TOKEN = "admin-security-test-token"
KEY_PEPPER = "admin-security-test-pepper"

ADMIN_HEADERS = {
    "X-Admin-Token": ADMIN_TOKEN,
}

ADMIN_ENDPOINTS = [
    ("POST", "/admin/services", {"name": "test-service"}),
    ("GET", "/admin/services", None),
    ("PATCH", "/admin/services/missing", {"enabled": False}),
    ("DELETE", "/admin/services/missing", None),
    (
        "POST",
        "/admin/routes",
        {"service_id": "missing", "path_prefix": "/api/test"},
    ),
    (
        "POST",
        "/admin/upstreams",
        {"service_id": "missing", "url": "http://localhost"},
    ),
    ("POST", "/admin/api-keys", {"name": "test-client"}),
    ("DELETE", "/admin/api-keys/missing", None),
    ("GET", "/admin/health", None),
]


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


@pytest.mark.parametrize(
    "method,path,payload",
    ADMIN_ENDPOINTS,
)
@pytest.mark.parametrize(
    "token",
    [
        None,
        "",
        "incorrect-token",
        "ADMIN-SECURITY-TEST-TOKEN",
        "admin-security-test-token-extra",
        " admin-security-test-token",
        "admin-security-test-token ",
    ],
)
async def test_admin_rejects_invalid_credentials(
    gateway,
    method,
    path,
    payload,
    token,
):
    app, client = gateway

    initial_version = app.state.store.snapshot().version

    headers = {}

    if token is not None:
        headers["X-Admin-Token"] = token

    response = await client.request(
        method,
        path,
        headers=headers,
        json=payload,
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or missing admin token"

    assert app.state.store.snapshot().version == initial_version


@pytest.mark.parametrize(
    "method,path,payload",
    ADMIN_ENDPOINTS,
)
@pytest.mark.parametrize(
    "tokens",
    [
        [ADMIN_TOKEN, ADMIN_TOKEN],
        [ADMIN_TOKEN, "wrong-token"],
        ["wrong-token", ADMIN_TOKEN],
        ["wrong-token", "wrong-token"],
    ],
)
async def test_admin_rejects_duplicate_credentials(
    gateway,
    method,
    path,
    payload,
    tokens,
):
    app, client = gateway

    initial_version = app.state.store.snapshot().version

    response = await client.request(
        method,
        path,
        headers=[
            ("X-Admin-Token", tokens[0]),
            ("x-admin-token", tokens[1]),
        ],
        json=payload,
    )

    assert response.status_code == 401
    assert app.state.store.snapshot().version == initial_version


@pytest.mark.parametrize(
    "header_name",
    [
        "X-Admin-Token",
        "x-admin-token",
        "X-ADMIN-TOKEN",
    ],
)
async def test_admin_accepts_case_insensitive_header(
    gateway,
    header_name,
):
    _, client = gateway

    response = await client.get(
        "/admin/health",
        headers={header_name: ADMIN_TOKEN},
    )

    assert response.status_code == 200


async def test_api_key_cannot_replace_admin_token(gateway):
    app, client = gateway

    _, raw_key = app.state.store.create_api_key(
        name="ordinary-client",
    )

    response = await client.get(
        "/admin/services",
        headers={"X-Admin-Token": raw_key},
    )

    assert response.status_code == 401


async def test_bearer_token_cannot_replace_admin_header(gateway):
    _, client = gateway

    response = await client.get(
        "/admin/services",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )

    assert response.status_code == 401


async def test_empty_configured_admin_token_is_rejected(gateway):
    app, client = gateway

    app.state.settings.admin_token = ""

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 401


async def test_unauthorized_request_never_calls_backend(gateway):
    app, client = gateway

    backend = AsyncMock()
    app.state.configuration_backend = backend

    response = await client.post(
        "/admin/services",
        json={"name": "unauthorized-service"},
    )

    assert response.status_code == 401
    backend.create_service.assert_not_awaited()


async def test_explicit_backend_is_used(gateway):
    app, client = gateway

    backend = AsyncMock()
    backend.list_services.return_value = [
        Service(
            id="svc_injected",
            name="injected-service",
        )
    ]

    app.state.configuration_backend = backend

    response = await client.get(
        "/admin/services",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()[0]["id"] == "svc_injected"

    backend.list_services.assert_awaited_once_with()

    assert app.state.store.list_services() == []


async def test_memory_backend_fallback(gateway):
    app, client = gateway

    response = await client.post(
        "/admin/services",
        headers=ADMIN_HEADERS,
        json={"name": "fallback-service"},
    )

    assert response.status_code == 201

    service_id = response.json()["id"]

    assert app.state.store.get_service(service_id) is not None


async def test_explicit_memory_backend(gateway):
    app, client = gateway

    app.state.configuration_backend = InMemoryConfigurationBackend(
        app.state.store,
    )

    response = await client.post(
        "/admin/services",
        headers=ADMIN_HEADERS,
        json={"name": "explicit-memory-service"},
    )

    assert response.status_code == 201
    assert len(app.state.store.list_services()) == 1


async def test_runtime_store_without_backend_fails_closed(gateway):
    app, client = gateway

    runtime = RuntimeConfigurationStore(KEY_PEPPER)
    runtime.publish_snapshot(ConfigSnapshot(version=1))

    app.state.store = runtime

    response = await client.post(
        "/admin/services",
        headers=ADMIN_HEADERS,
        json={"name": "must-not-be-created"},
    )

    assert response.status_code == 503
    assert runtime.snapshot().services == {}


async def test_initial_admin_health(gateway):
    _, client = gateway

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200

    result = response.json()

    assert result["status"] == "ok"
    assert result["snapshot_version"] == 1
    assert result["upstreams_total"] == 0
    assert result["upstreams_healthy"] == 0


async def test_admin_health_tracks_memory_configuration(gateway):
    app, client = gateway

    store = app.state.store
    service = store.create_service("health-service")

    store.create_upstream(
        service_id=service.id,
        url="http://localhost:8001",
    )

    unhealthy = store.create_upstream(
        service_id=service.id,
        url="http://localhost:8002",
    )

    store.create_upstream(
        service_id=service.id,
        url="http://localhost:8003",
        enabled=False,
    )

    store.set_upstream_health(unhealthy.id, False)

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200

    result = response.json()

    assert result["snapshot_version"] == store.snapshot().version
    assert result["upstreams_total"] == 3
    assert result["upstreams_healthy"] == 1


async def test_uninitialized_runtime_health_fails_closed(gateway):
    app, client = gateway

    app.state.store = RuntimeConfigurationStore(KEY_PEPPER)

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 503


async def test_runtime_health_publication(gateway):
    app, client = gateway

    runtime = RuntimeConfigurationStore(KEY_PEPPER)

    service = Service(
        id="svc_health",
        name="runtime-health-service",
    )

    upstream = Upstream(
        id="ups_health",
        service_id=service.id,
        url="http://localhost:8001",
    )

    snapshot = ConfigSnapshot(
        version=7,
        services={service.id: service},
        upstreams={upstream.id: upstream},
    )

    runtime.publish_snapshot(snapshot)
    app.state.store = runtime

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["snapshot_version"] == 7
    assert response.json()["upstreams_total"] == 1
    assert response.json()["upstreams_healthy"] == 0

    runtime.set_upstream_health(
        upstream.id,
        True,
        expected_generation=runtime.generation,
    )

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.json()["upstreams_healthy"] == 1


async def test_runtime_health_unavailability_and_recovery(gateway):
    app, client = gateway

    runtime = RuntimeConfigurationStore(KEY_PEPPER)
    runtime.publish_snapshot(ConfigSnapshot(version=3))

    app.state.store = runtime

    runtime.mark_unavailable()

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 503

    runtime.publish_snapshot(ConfigSnapshot(version=4))

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["snapshot_version"] == 4


async def test_api_key_response_is_not_cacheable(gateway):
    _, client = gateway

    response = await client.post(
        "/admin/api-keys",
        headers=ADMIN_HEADERS,
        json={"name": "secure-client"},
    )

    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Pragma"] == "no-cache"


async def test_api_key_response_never_exposes_hash(gateway):
    app, client = gateway

    response = await client.post(
        "/admin/api-keys",
        headers=ADMIN_HEADERS,
        json={
            "name": "secure-client",
            "scopes": ["read"],
        },
    )

    assert response.status_code == 201

    result = response.json()

    assert set(result) == {
        "id",
        "name",
        "api_key",
        "scopes",
        "expires_at",
        "created_at",
    }

    assert result["api_key"].startswith("gx_live_")

    record = app.state.store.snapshot().api_keys[result["id"]]

    assert record.key_hash != result["api_key"]
    assert record.key_hash not in response.text
    assert KEY_PEPPER not in response.text


async def test_api_key_revocation(gateway):
    app, client = gateway

    created = await client.post(
        "/admin/api-keys",
        headers=ADMIN_HEADERS,
        json={"name": "revocable-client"},
    )

    assert created.status_code == 201

    result = created.json()

    assert (
        app.state.store.authenticate_key(
            result["api_key"],
        )
        is not None
    )

    revoked = await client.delete(
        f"/admin/api-keys/{result['id']}",
        headers=ADMIN_HEADERS,
    )

    assert revoked.status_code == 204
    assert revoked.content == b""

    assert (
        app.state.store.authenticate_key(
            result["api_key"],
        )
        is None
    )


async def test_missing_api_key_revocation(gateway):
    _, client = gateway

    response = await client.delete(
        "/admin/api-keys/key_missing",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 404


async def test_health_never_exposes_credentials(gateway):
    app, client = gateway

    record, raw_key = app.state.store.create_api_key(
        name="private-client",
    )

    response = await client.get(
        "/admin/health",
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200

    for secret in [
        raw_key,
        record.key_hash,
        KEY_PEPPER,
        ADMIN_TOKEN,
    ]:
        assert secret not in response.text
