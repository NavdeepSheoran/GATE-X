"""End-to-end tests for persistent gateway configuration and forwarding."""

import asyncio

import httpx
import pytest
import pytest_asyncio
from demo_service.app import app as demo_app

from gatex.config import Settings
from gatex.main import create_app

pytest.importorskip("asyncpg")

from test_proxy_e2e import FakeAsyncRedis  # noqa: E402
from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as database_pytestmark  # noqa: E402

database = database_fixture
pytestmark = database_pytestmark

ADMIN_TOKEN = "persistent-e2e-admin"
KEY_PEPPER = "persistent-e2e-pepper"

ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}

PROXY_PATH = "/api/demo/items"


@pytest_asyncio.fixture
async def gateway(database, monkeypatch):  # noqa: F811
    """Run the actual application lifecycle against an isolated database."""
    pool, schema = database

    monkeypatch.setattr(
        "gatex.db.pool.create_database_pool",
        lambda settings: pool,
    )

    settings = Settings(
        database_enabled=True,
        admin_token=ADMIN_TOKEN,
        key_pepper=KEY_PEPPER,
        allowed_upstream_hosts="demo-upstream",
        circuit_failure_threshold=3,
        circuit_cooldown_seconds=30.0,
    )

    fake_redis = FakeAsyncRedis()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=demo_app),
        follow_redirects=False,
    ) as upstream_client:
        app = create_app(
            settings=settings,
            redis_client=fake_redis,
            http_client=upstream_client,
            enable_health_probes=False,
        )

        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://gatex",
                ) as client,
            ):
                yield app, client, fake_redis, pool, schema

        finally:
            await pool.start()


async def admin_post(client, path, payload):
    """Create configuration through the public administrative API."""
    response = await client.post(
        path,
        headers=ADMIN_HEADERS,
        json=payload,
    )

    assert response.status_code == 201, response.text

    return response.json()


async def create_key(
    client,
    name="persistent-client",
    scopes=None,
):
    """Create an API key through the administrative API."""
    if scopes is None:
        scopes = ["demo:read"]

    return await admin_post(
        client,
        "/admin/api-keys",
        {
            "name": name,
            "scopes": scopes,
        },
    )


async def bootstrap(
    gateway,
    rate_limit=100,
    required_scope="demo:read",
    probe=True,
):
    """Create a complete persistent gateway configuration."""
    app, client, _, _, _ = gateway

    service = await admin_post(
        client,
        "/admin/services",
        {"name": "persistent-demo"},
    )

    upstream = await admin_post(
        client,
        "/admin/upstreams",
        {
            "service_id": service["id"],
            "url": "http://demo-upstream",
            "health_path": "/health",
        },
    )

    assert upstream["healthy"] is False

    route = await admin_post(
        client,
        "/admin/routes",
        {
            "service_id": service["id"],
            "path_prefix": "/api/demo",
            "methods": [
                "GET",
                "POST",
                "PATCH",
                "DELETE",
            ],
            "required_scope": required_scope,
            "rate_limit_per_minute": rate_limit,
            "timeout_seconds": 5.0,
            "auth_required": True,
        },
    )

    key = await create_key(client)

    if probe:
        await app.state.health_checker.probe_once()

        snapshot = app.state.store.snapshot()

        assert snapshot.upstreams[upstream["id"]].healthy

    return service, upstream, route, key


def key_headers(key):
    return {"X-API-Key": key["api_key"]}


async def assert_version(app, expected):
    """Verify consistency between PostgreSQL, manager and runtime."""
    repository = app.state.configuration_repository
    manager = app.state.configuration_manager
    snapshot = app.state.store.snapshot()

    assert manager.is_initialized
    assert manager.is_available

    assert manager.version == expected
    assert snapshot.version == expected

    assert await repository.get_current_version() == expected

    return snapshot


async def test_persistent_gateway_database_isolation(gateway):
    app, _, _, pool, schema = gateway

    async with pool.acquire() as connection:
        assert await connection.fetchval("SELECT current_database()") == "gatex_test"

        assert await connection.fetchval("SELECT current_schema()") == schema

    snapshot = await assert_version(app, 1)

    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert snapshot.api_keys == {}


async def test_admin_configuration_reaches_proxy(gateway):
    app, client, _, _, _ = gateway

    service, upstream, route, key = await bootstrap(gateway)

    snapshot = await assert_version(app, 5)

    assert service["id"] in snapshot.services
    assert upstream["id"] in snapshot.upstreams
    assert route["id"] in snapshot.routes
    assert key["id"] in snapshot.api_keys

    repository = app.state.configuration_repository

    persisted = await repository.load_snapshot()

    assert persisted.version == 5
    assert persisted.services == snapshot.services
    assert persisted.routes == snapshot.routes
    assert persisted.api_keys == snapshot.api_keys

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 200
    assert response.json()["method"] == "GET"
    assert response.json()["path"] == PROXY_PATH


async def test_upstream_requires_successful_health_probe(gateway):
    app, client, _, _, _ = gateway

    _, upstream, _, key = await bootstrap(
        gateway,
        probe=False,
    )

    before = await assert_version(app, 5)

    assert not before.upstreams[upstream["id"]].healthy

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 503

    await app.state.health_checker.probe_once()

    after = await assert_version(app, 5)

    assert after.upstreams[upstream["id"]].healthy

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "method",
    ["GET", "POST", "PATCH", "DELETE"],
)
async def test_persistent_proxy_http_semantics(gateway, method):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    response = await client.request(
        method,
        f"{PROXY_PATH}?foo=bar",
        headers=key_headers(key),
        content=(b'{"ok":true}' if method in {"POST", "PATCH"} else b""),
    )

    assert response.status_code == 200

    payload = response.json()

    assert payload["method"] == method
    assert payload["path"] == PROXY_PATH
    assert payload["query"] == {"foo": "bar"}

    assert "X-Request-ID" in response.headers

    await assert_version(app, 5)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-API-Key": ""},
        {"X-API-Key": "invalid-key"},
        {"X-API-Key": "gx_live_invalid"},
        {"Authorization": "Bearer gx_live_invalid"},
    ],
)
async def test_persistent_proxy_rejects_invalid_credentials(
    gateway,
    headers,
):
    app, client, _, _, _ = gateway

    await bootstrap(gateway)

    response = await client.get(
        PROXY_PATH,
        headers=headers,
    )

    assert response.status_code == 401

    await assert_version(app, 5)


async def test_persistent_proxy_rejects_insufficient_scope(gateway):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(
        gateway,
        required_scope="demo:write",
    )

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 403

    writer = await create_key(
        client,
        name="writer",
        scopes=["demo:write"],
    )

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(writer),
    )

    assert response.status_code == 200

    await assert_version(app, 6)


async def test_persistent_proxy_accepts_bearer_credentials(gateway):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    response = await client.get(
        PROXY_PATH,
        headers={
            "Authorization": f"Bearer {key['api_key']}",
        },
    )

    assert response.status_code == 200

    await assert_version(app, 5)


async def test_persistent_proxy_rate_limit(gateway):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(
        gateway,
        rate_limit=5,
    )

    responses = await asyncio.gather(
        *(
            client.get(
                PROXY_PATH,
                headers=key_headers(key),
            )
            for _ in range(10)
        )
    )

    codes = [response.status_code for response in responses]

    assert codes.count(200) == 5
    assert codes.count(429) == 5

    for response in responses:
        if response.status_code == 429:
            assert "Retry-After" in response.headers

    await assert_version(app, 5)


async def test_persistent_proxy_redis_failure(gateway):
    app, client, fake_redis, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 200

    fake_redis.fail_mode = True

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 503

    fake_redis.fail_mode = False

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 200

    await assert_version(app, 5)


async def test_persistent_proxy_circuit_breaker(gateway):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    for _ in range(3):
        response = await client.get(
            "/api/demo/fail",
            headers=key_headers(key),
        )

        assert response.status_code == 500

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 503

    await assert_version(app, 5)


async def test_persistent_unmatched_route(gateway):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    response = await client.get(
        "/api/unknown",
        headers=key_headers(key),
    )

    assert response.status_code == 404

    await assert_version(app, 5)


async def test_persistent_key_revocation_reaches_proxy(gateway):
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 200

    revoked = await client.delete(
        f"/admin/api-keys/{key['id']}",
        headers=ADMIN_HEADERS,
    )

    assert revoked.status_code == 204

    snapshot = await assert_version(app, 6)

    assert snapshot.api_keys[key["id"]].revoked

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 401

    persisted = await app.state.configuration_repository.load_snapshot()

    assert persisted.api_keys[key["id"]].revoked


async def test_persistent_service_deletion_reaches_proxy(gateway):
    app, client, _, _, _ = gateway

    service, upstream, route, key = await bootstrap(gateway)

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 200

    deleted = await client.delete(
        f"/admin/services/{service['id']}",
        headers=ADMIN_HEADERS,
    )

    assert deleted.status_code == 204

    snapshot = await assert_version(app, 6)

    assert service["id"] not in snapshot.services
    assert upstream["id"] not in snapshot.upstreams
    assert route["id"] not in snapshot.routes

    assert key["id"] in snapshot.api_keys

    response = await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )

    assert response.status_code == 404

    persisted = await app.state.configuration_repository.load_snapshot()

    assert service["id"] not in persisted.services
    assert upstream["id"] not in persisted.upstreams
    assert route["id"] not in persisted.routes
