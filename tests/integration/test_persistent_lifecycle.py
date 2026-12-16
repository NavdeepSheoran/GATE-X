"""Integration tests for the persistent application lifecycle."""

from unittest.mock import AsyncMock

import httpx
import pytest

from gatex.admin.manager import (
    ConfigurationManager,
    ConfigurationPublicationError,
    PersistentConfigurationBackend,
)
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.config import Settings
from gatex.main import create_app

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as database_pytestmark  # noqa: E402

database = database_fixture
pytestmark = database_pytestmark

ADMIN_TOKEN = "persistent-lifecycle-admin"
KEY_PEPPER = "persistent-lifecycle-pepper"

HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


def make_app(**kwargs):
    return create_app(
        settings=Settings(
            database_enabled=True,
            admin_token=ADMIN_TOKEN,
            key_pepper=KEY_PEPPER,
            allowed_upstream_hosts="localhost,127.0.0.1",
        ),
        enable_health_probes=False,
        **kwargs,
    )


def make_client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test-gateway",
        headers=HEADERS,
    )


def bind_test_pool(monkeypatch, pool):
    monkeypatch.setattr(
        "gatex.db.pool.create_database_pool",
        lambda settings: pool,
    )


async def test_persistent_application_before_startup():
    app = make_app()

    assert isinstance(
        app.state.store,
        RuntimeConfigurationStore,
    )

    assert app.state.database_pool is None
    assert app.state.configuration_manager is None
    assert app.state.configuration_repository is None
    assert app.state.configuration_backend is None

    async with make_client(app) as client:
        health = await client.get("/health")
        admin_health = await client.get("/admin/health")
        services = await client.get("/admin/services")

        created = await client.post(
            "/admin/services",
            json={"name": "must-not-be-created"},
        )

        proxy = await client.get("/api/unavailable")

    assert health.status_code == 503
    assert admin_health.status_code == 503
    assert services.status_code == 503
    assert created.status_code == 503
    assert proxy.status_code == 503


async def test_persistent_startup_and_shutdown(
    database,  # noqa: F811
    monkeypatch,
):
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    app = make_app()

    try:
        async with app.router.lifespan_context(app):
            manager = app.state.configuration_manager
            repository = app.state.configuration_repository
            backend = app.state.configuration_backend
            http_client = app.state.http_client

            assert app.state.database_pool is pool

            assert isinstance(
                manager,
                ConfigurationManager,
            )

            assert isinstance(
                backend,
                PersistentConfigurationBackend,
            )

            assert manager.is_initialized
            assert manager.is_available
            assert manager.version == 1

            assert await repository.get_current_version() == 1

            assert app.state.store.snapshot().version == 1

            assert app.state.health_checker is not None

            assert not http_client.is_closed

            async with make_client(app) as client:
                health = await client.get("/health")
                admin_health = await client.get("/admin/health")
                services = await client.get("/admin/services")

            assert health.status_code == 200
            assert health.json()["snapshot_version"] == 1

            assert admin_health.status_code == 200
            assert services.status_code == 200
            assert services.json() == []

        assert not manager.is_initialized
        assert not manager.is_available

        assert not pool.is_initialized
        assert http_client.is_closed

        assert app.state.database_pool is None
        assert app.state.configuration_manager is None
        assert app.state.configuration_repository is None
        assert app.state.configuration_backend is None
        assert app.state.health_checker is None

        async with make_client(app) as client:
            health = await client.get("/health")
            services = await client.get("/admin/services")

        assert health.status_code == 503
        assert services.status_code == 503

    finally:
        await pool.start()


async def test_persistent_admin_write_survives_restart(
    database,  # noqa: F811
    monkeypatch,
):
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    app = make_app()

    try:
        async with app.router.lifespan_context(app):
            async with make_client(app) as client:
                response = await client.post(
                    "/admin/services",
                    json={"name": "restart-persistent-service"},
                )

                assert response.status_code == 201

                service_id = response.json()["id"]

            assert app.state.store.snapshot().version == 2

            assert await app.state.configuration_repository.get_current_version() == 2

        assert not pool.is_initialized

        async with app.router.lifespan_context(app):
            manager = app.state.configuration_manager

            assert manager.is_initialized
            assert manager.is_available
            assert manager.version == 2

            snapshot = app.state.store.snapshot()

            assert snapshot.version == 2

            assert snapshot.services[service_id].name == "restart-persistent-service"

            async with make_client(app) as client:
                response = await client.get("/admin/services")

            assert response.status_code == 200
            assert len(response.json()) == 1
            assert response.json()[0]["id"] == service_id

        assert not pool.is_initialized

    finally:
        await pool.start()


async def test_snapshot_failure_prevents_startup(
    database,  # noqa: F811
    monkeypatch,
):
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    load_mock = AsyncMock(side_effect=RuntimeError("Simulated snapshot initialization failure"))

    monkeypatch.setattr(
        "gatex.db.repositories.configuration.ConfigurationRepository.load_snapshot",
        load_mock,
    )

    app = make_app()

    try:
        with pytest.raises(ConfigurationPublicationError):
            async with app.router.lifespan_context(app):
                pytest.fail("Application must not start without configuration")

        load_mock.assert_awaited_once()

        assert not pool.is_initialized

        assert app.state.database_pool is None
        assert app.state.configuration_manager is None
        assert app.state.configuration_repository is None
        assert app.state.configuration_backend is None

        async with make_client(app) as client:
            health = await client.get("/health")
            services = await client.get("/admin/services")
            proxy = await client.get("/api/unavailable")

        assert health.status_code == 503
        assert services.status_code == 503
        assert proxy.status_code == 503

    finally:
        await pool.start()


async def test_persistent_readiness_during_recovery(
    database,  # noqa: F811
    monkeypatch,
):
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    app = make_app()

    try:
        async with app.router.lifespan_context(app):
            manager = app.state.configuration_manager
            repository = app.state.configuration_repository

            original_load = repository.load_snapshot

            load_mock = AsyncMock(
                side_effect=RuntimeError("Simulated configuration refresh failure")
            )

            monkeypatch.setattr(
                repository,
                "load_snapshot",
                load_mock,
            )

            with pytest.raises(ConfigurationPublicationError):
                await manager.refresh()

            assert not manager.is_available

            async with make_client(app) as client:
                health = await client.get("/health")
                admin_health = await client.get("/admin/health")
                services = await client.get("/admin/services")
                proxy = await client.get("/api/unavailable")

                assert health.status_code == 503
                assert admin_health.status_code == 503
                assert services.status_code == 503
                assert proxy.status_code == 503

                monkeypatch.setattr(
                    repository,
                    "load_snapshot",
                    original_load,
                )

                await manager.refresh()

                assert manager.is_initialized
                assert manager.is_available

                health = await client.get("/health")
                admin_health = await client.get("/admin/health")
                services = await client.get("/admin/services")

                assert health.status_code == 200
                assert admin_health.status_code == 200
                assert services.status_code == 200

    finally:
        await pool.start()


async def test_external_http_client_remains_open(
    database,  # noqa: F811
    monkeypatch,
):
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    try:
        async with httpx.AsyncClient() as external_client:
            app = make_app(http_client=external_client)

            async with app.router.lifespan_context(app):
                assert app.state.http_client is external_client
                assert not external_client.is_closed

            assert not external_client.is_closed
            assert not pool.is_initialized

    finally:
        await pool.start()
