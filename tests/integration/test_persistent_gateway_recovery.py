"""End-to-end tests for persistent configuration changes and recovery."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from demo_service.app import app as demo_app

from gatex.admin.manager import ConfigurationPublicationError
from gatex.config import Settings
from gatex.main import create_app

pytest.importorskip("asyncpg")

from test_persistent_gateway_e2e import (  # noqa: E402
    ADMIN_HEADERS,
    ADMIN_TOKEN,
    KEY_PEPPER,
    PROXY_PATH,
    assert_version,
    bootstrap,
    create_key,
    key_headers,
)
from test_persistent_gateway_e2e import gateway as gateway_fixture  # noqa: E402
from test_proxy_e2e import FakeAsyncRedis  # noqa: E402
from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as database_pytestmark  # noqa: E402

database = database_fixture
gateway = gateway_fixture
pytestmark = database_pytestmark


@asynccontextmanager
async def running_gateway(pool, schema, monkeypatch):
    """Create a fresh gateway using an existing persistent database."""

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


async def proxy_request(client, key):
    """Send an authenticated request through the gateway."""
    return await client.get(
        PROXY_PATH,
        headers=key_headers(key),
    )


async def update_service(client, service_id, payload):
    """Update a persistent service through the Admin API."""
    response = await client.patch(
        f"/admin/services/{service_id}",
        headers=ADMIN_HEADERS,
        json=payload,
    )

    assert response.status_code == 200

    return response.json()


async def test_service_disable_and_reenable(gateway):  # noqa: F811
    """Service availability changes must immediately reach the proxy."""
    app, client, _, _, _ = gateway

    service, upstream, route, key = await bootstrap(gateway)

    response = await proxy_request(client, key)

    assert response.status_code == 200

    disabled = await update_service(
        client,
        service["id"],
        {"enabled": False},
    )

    assert disabled["enabled"] is False

    snapshot = await assert_version(app, 6)

    assert not snapshot.services[service["id"]].enabled
    assert route["id"] in snapshot.routes
    assert upstream["id"] in snapshot.upstreams

    response = await proxy_request(client, key)

    assert response.status_code in {404, 503}

    persisted = await app.state.configuration_repository.load_snapshot()

    assert not persisted.services[service["id"]].enabled

    enabled = await update_service(
        client,
        service["id"],
        {"enabled": True},
    )

    assert enabled["enabled"] is True

    snapshot = await assert_version(app, 7)

    assert snapshot.services[service["id"]].enabled

    await app.state.health_checker.probe_once()

    response = await proxy_request(client, key)

    assert response.status_code == 200

    await assert_version(app, 7)


async def test_service_metadata_update_preserves_routing(
    gateway,  # noqa: F811
):
    """Metadata changes must not disrupt healthy upstream routing."""
    app, client, _, _, _ = gateway

    service, upstream, route, key = await bootstrap(gateway)

    updated = await update_service(
        client,
        service["id"],
        {
            "name": "renamed-persistent-service",
            "description": "Updated persistent metadata",
        },
    )

    assert updated["name"] == "renamed-persistent-service"
    assert updated["description"] == "Updated persistent metadata"

    snapshot = await assert_version(app, 6)

    assert snapshot.upstreams[upstream["id"]].healthy
    assert snapshot.routes[route["id"]].service_id == service["id"]

    response = await proxy_request(client, key)

    assert response.status_code == 200

    persisted = await app.state.configuration_repository.load_snapshot()

    assert persisted.services[service["id"]].name == ("renamed-persistent-service")


async def test_fresh_application_recovers_configuration(
    database,  # noqa: F811
    monkeypatch,
):
    """A fresh application must recover configuration from PostgreSQL."""
    pool, schema = database

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as first:
        first_app, first_client, _, _, _ = first

        service, upstream, route, key = await bootstrap(first)

        response = await proxy_request(first_client, key)

        assert response.status_code == 200

        first_snapshot = await assert_version(first_app, 5)

        first_manager = first_app.state.configuration_manager
        first_store = first_app.state.store

    assert not first_manager.is_initialized
    assert not first_manager.is_available

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as second:
        second_app, second_client, _, _, _ = second

        assert second_app is not first_app
        assert second_app.state.store is not first_store
        assert second_app.state.configuration_manager is not first_manager

        snapshot = await assert_version(second_app, 5)

        assert snapshot.services == first_snapshot.services
        assert snapshot.routes == first_snapshot.routes
        assert snapshot.api_keys == first_snapshot.api_keys

        assert service["id"] in snapshot.services
        assert route["id"] in snapshot.routes
        assert upstream["id"] in snapshot.upstreams
        assert key["id"] in snapshot.api_keys

        assert not snapshot.upstreams[upstream["id"]].healthy

        response = await proxy_request(second_client, key)

        assert response.status_code == 503

        await second_app.state.health_checker.probe_once()

        snapshot = await assert_version(second_app, 5)

        assert snapshot.upstreams[upstream["id"]].healthy

        response = await proxy_request(second_client, key)

        assert response.status_code == 200

        assert response.json()["path"] == PROXY_PATH

        await assert_version(second_app, 5)


async def test_revoked_key_remains_rejected_after_restart(
    database,  # noqa: F811
    monkeypatch,
):
    """Revoked credentials must not become valid after a restart."""
    pool, schema = database

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as first:
        app, client, _, _, _ = first

        _, _, _, revoked_key = await bootstrap(first)

        active_key = await create_key(
            client,
            name="active-client",
        )

        assert (await proxy_request(client, revoked_key)).status_code == 200

        assert (await proxy_request(client, active_key)).status_code == 200

        response = await client.delete(
            f"/admin/api-keys/{revoked_key['id']}",
            headers=ADMIN_HEADERS,
        )

        assert response.status_code == 204

        snapshot = await assert_version(app, 7)

        assert snapshot.api_keys[revoked_key["id"]].revoked
        assert not snapshot.api_keys[active_key["id"]].revoked

        assert (await proxy_request(client, revoked_key)).status_code == 401

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as second:
        app, client, _, _, _ = second

        snapshot = await assert_version(app, 7)

        assert snapshot.api_keys[revoked_key["id"]].revoked
        assert not snapshot.api_keys[active_key["id"]].revoked

        await app.state.health_checker.probe_once()

        assert (await proxy_request(client, revoked_key)).status_code == 401

        assert (await proxy_request(client, active_key)).status_code == 200

        await assert_version(app, 7)


async def test_deleted_configuration_does_not_return_after_restart(
    database,  # noqa: F811
    monkeypatch,
):
    """Deleted services and dependent records must remain deleted."""
    pool, schema = database

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as first:
        app, client, _, _, _ = first

        service, upstream, route, key = await bootstrap(first)

        assert (await proxy_request(client, key)).status_code == 200

        response = await client.delete(
            f"/admin/services/{service['id']}",
            headers=ADMIN_HEADERS,
        )

        assert response.status_code == 204

        snapshot = await assert_version(app, 6)

        assert service["id"] not in snapshot.services
        assert route["id"] not in snapshot.routes
        assert upstream["id"] not in snapshot.upstreams

        assert (await proxy_request(client, key)).status_code == 404

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as second:
        app, client, _, _, _ = second

        snapshot = await assert_version(app, 6)

        assert service["id"] not in snapshot.services
        assert route["id"] not in snapshot.routes
        assert upstream["id"] not in snapshot.upstreams

        assert key["id"] in snapshot.api_keys

        await app.state.health_checker.probe_once()

        response = await proxy_request(client, key)

        assert response.status_code == 404

        services = await client.get(
            "/admin/services",
            headers=ADMIN_HEADERS,
        )

        assert services.status_code == 200
        assert services.json() == []

        await assert_version(app, 6)


async def test_disabled_service_remains_disabled_after_restart(
    database,  # noqa: F811
    monkeypatch,
):
    """Persisted disabled services must not accept traffic on restart."""
    pool, schema = database

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as first:
        app, client, _, _, _ = first

        service, _, _, key = await bootstrap(first)

        assert (await proxy_request(client, key)).status_code == 200

        await update_service(
            client,
            service["id"],
            {"enabled": False},
        )

        snapshot = await assert_version(app, 6)

        assert not snapshot.services[service["id"]].enabled

    async with running_gateway(
        pool,
        schema,
        monkeypatch,
    ) as second:
        app, client, _, _, _ = second

        snapshot = await assert_version(app, 6)

        assert not snapshot.services[service["id"]].enabled

        await app.state.health_checker.probe_once()

        response = await proxy_request(client, key)

        assert response.status_code in {404, 503}

        await update_service(
            client,
            service["id"],
            {"enabled": True},
        )

        await app.state.health_checker.probe_once()

        snapshot = await assert_version(app, 7)

        assert snapshot.services[service["id"]].enabled

        assert (await proxy_request(client, key)).status_code == 200


async def test_proxy_fails_closed_during_publication_failure(
    gateway,  # noqa: F811
    monkeypatch,
):
    """Unavailable configuration must never permit stale proxy traffic."""
    app, client, _, _, _ = gateway

    _, _, _, key = await bootstrap(gateway)

    assert (await proxy_request(client, key)).status_code == 200

    repository = app.state.configuration_repository
    manager = app.state.configuration_manager

    original_load = repository.load_snapshot

    failed_load = AsyncMock(side_effect=RuntimeError("Simulated configuration publication failure"))

    with monkeypatch.context() as patch:
        patch.setattr(
            repository,
            "load_snapshot",
            failed_load,
        )

        with pytest.raises(ConfigurationPublicationError):
            await manager.refresh()

        assert not manager.is_available

        failed_load.assert_awaited_once()

        health = await client.get("/health")

        assert health.status_code == 503

        response = await proxy_request(client, key)

        assert response.status_code == 503

        services = await client.get(
            "/admin/services",
            headers=ADMIN_HEADERS,
        )

        assert services.status_code == 503

        await app.state.health_checker.probe_once()

        assert not manager.is_available

    assert repository.load_snapshot == original_load

    await manager.refresh()

    await assert_version(app, 5)

    await app.state.health_checker.probe_once()

    response = await proxy_request(client, key)

    assert response.status_code == 200

    health = await client.get("/health")

    assert health.status_code == 200


async def test_committed_revocation_survives_publication_failure(
    gateway,  # noqa: F811
    monkeypatch,
):
    """A committed revocation must never permit stale credentials."""
    app, client, _, _, _ = gateway

    _, _, _, revoked_key = await bootstrap(gateway)

    active_key = await create_key(
        client,
        name="unaffected-client",
    )

    assert (await proxy_request(client, revoked_key)).status_code == 200

    assert (await proxy_request(client, active_key)).status_code == 200

    repository = app.state.configuration_repository
    manager = app.state.configuration_manager

    await assert_version(app, 6)

    with monkeypatch.context() as patch:
        patch.setattr(
            repository,
            "load_snapshot",
            AsyncMock(side_effect=RuntimeError("Simulated post-commit publication failure")),
        )

        response = await client.delete(
            f"/admin/api-keys/{revoked_key['id']}",
            headers=ADMIN_HEADERS,
        )

        assert response.status_code == 503

        assert "may already be committed" in response.json()["detail"]

        assert not manager.is_available

        assert await repository.get_current_version() == 7

        assert (await proxy_request(client, revoked_key)).status_code == 503

        assert (await proxy_request(client, active_key)).status_code == 503

    await manager.refresh()

    snapshot = await assert_version(app, 7)

    assert snapshot.api_keys[revoked_key["id"]].revoked
    assert not snapshot.api_keys[active_key["id"]].revoked

    await app.state.health_checker.probe_once()

    assert (await proxy_request(client, revoked_key)).status_code == 401

    assert (await proxy_request(client, active_key)).status_code == 200

    await assert_version(app, 7)
