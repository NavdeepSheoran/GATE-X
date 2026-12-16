"""Integration tests for the GATE-X application lifecycle."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from gatex.config import Settings
from gatex.main import create_app

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402

from gatex.db.pool import DatabasePool  # noqa: E402

database = database_fixture


def bind_test_pool(monkeypatch, pool):
    """Use an isolated, migrated PostgreSQL schema."""
    monkeypatch.setattr(
        "gatex.db.pool.create_database_pool",
        lambda settings: pool,
    )


async def test_lifecycle_database_disabled() -> None:
    """Verify application startup without PostgreSQL."""
    settings = Settings(database_enabled=False)

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    assert app.state.database_pool is None

    async with app.router.lifespan_context(app):
        assert app.state.database_pool is None
        assert not app.state.http_client.is_closed

        client = app.state.http_client

    assert client.is_closed
    assert app.state.database_pool is None


async def test_lifecycle_database_enabled(
    database,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PostgreSQL initialization and shutdown."""
    pool, schema = database

    bind_test_pool(monkeypatch, pool)

    app = create_app(
        settings=Settings(database_enabled=True),
        enable_health_probes=False,
    )

    assert app.state.database_pool is None

    try:
        async with app.router.lifespan_context(app):
            assert app.state.database_pool is pool
            assert isinstance(pool, DatabasePool)
            assert pool.is_initialized
            assert await pool.health_check()

            async with pool.acquire() as connection:
                assert await connection.fetchval("SELECT current_database()") == "gatex_test"

                assert await connection.fetchval("SELECT current_schema()") == schema

                assert await connection.fetchval("SELECT 1") == 1

            stats = pool.stats()

            assert stats["min_size"] == 1
            assert stats["max_size"] == 5

            assert app.state.configuration_manager.is_initialized
            assert app.state.configuration_manager.is_available
            assert app.state.store.snapshot().version == 1

        assert not pool.is_initialized
        assert app.state.database_pool is None

    finally:
        await pool.start()


async def test_lifecycle_database_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cleanup when database initialization fails."""
    pool = DatabasePool("postgresql://127.0.0.1/gatex_test")

    start_mock = AsyncMock(side_effect=RuntimeError("Simulated database startup failure"))

    close_mock = AsyncMock()

    monkeypatch.setattr(pool, "start", start_mock)
    monkeypatch.setattr(pool, "close", close_mock)

    bind_test_pool(monkeypatch, pool)

    app = create_app(
        settings=Settings(database_enabled=True),
        enable_health_probes=False,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated database startup failure",
    ):
        async with app.router.lifespan_context(app):
            pytest.fail("Application should not start")

    start_mock.assert_awaited_once()
    close_mock.assert_awaited_once()

    assert app.state.database_pool is None
    assert app.state.configuration_manager is None
    assert app.state.configuration_repository is None
    assert app.state.configuration_backend is None


async def test_lifecycle_database_health_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cleanup when the startup health check fails."""
    pool = DatabasePool("postgresql://127.0.0.1/gatex_test")

    start_mock = AsyncMock()
    health_mock = AsyncMock(return_value=False)
    close_mock = AsyncMock()

    monkeypatch.setattr(pool, "start", start_mock)
    monkeypatch.setattr(pool, "health_check", health_mock)
    monkeypatch.setattr(pool, "close", close_mock)

    bind_test_pool(monkeypatch, pool)

    app = create_app(
        settings=Settings(database_enabled=True),
        enable_health_probes=False,
    )

    with pytest.raises(
        RuntimeError,
        match="PostgreSQL startup health check failed",
    ):
        async with app.router.lifespan_context(app):
            pytest.fail("Unhealthy database should prevent startup")

    start_mock.assert_awaited_once()
    health_mock.assert_awaited_once()
    close_mock.assert_awaited_once()

    assert app.state.database_pool is None
    assert app.state.configuration_manager is None
    assert app.state.configuration_repository is None
    assert app.state.configuration_backend is None


async def test_lifecycle_external_http_client() -> None:
    """Verify externally supplied clients are not closed."""
    async with httpx.AsyncClient() as client:
        app = create_app(
            settings=Settings(database_enabled=False),
            http_client=client,
            enable_health_probes=False,
        )

        async with app.router.lifespan_context(app):
            assert app.state.http_client is client
            assert not client.is_closed

        assert not client.is_closed


async def test_lifecycle_application_restart(
    database,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify repeated application startup and shutdown."""
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    app = create_app(
        settings=Settings(database_enabled=True),
        enable_health_probes=False,
    )

    try:
        async with app.router.lifespan_context(app):
            first_manager = app.state.configuration_manager

            assert app.state.database_pool is pool
            assert pool.is_initialized
            assert await pool.health_check()

            assert first_manager.is_initialized
            assert first_manager.is_available

        assert not pool.is_initialized
        assert not first_manager.is_initialized
        assert not first_manager.is_available
        assert app.state.database_pool is None

        async with app.router.lifespan_context(app):
            second_manager = app.state.configuration_manager

            assert second_manager is not first_manager
            assert app.state.database_pool is pool

            assert pool.is_initialized
            assert await pool.health_check()

            assert second_manager.is_initialized
            assert second_manager.is_available

        assert not pool.is_initialized
        assert not second_manager.is_initialized
        assert not second_manager.is_available

        assert app.state.database_pool is None
        assert app.state.configuration_manager is None

    finally:
        await pool.start()


async def test_health_endpoint_during_lifecycle(
    database,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify gateway health throughout the persistent lifecycle."""
    pool, _ = database

    bind_test_pool(monkeypatch, pool)

    app = create_app(
        settings=Settings(database_enabled=True),
        enable_health_probes=False,
    )

    try:
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            before_startup = await client.get("/health")

            assert before_startup.status_code == 503

            async with app.router.lifespan_context(app):
                response = await client.get("/health")

                assert response.status_code == 200
                assert response.json()["status"] == "ok"
                assert response.json()["snapshot_version"] == 1

                assert await pool.health_check()

            after_shutdown = await client.get("/health")

            assert after_shutdown.status_code == 503

        assert app.state.database_pool is None
        assert not pool.is_initialized

    finally:
        await pool.start()
