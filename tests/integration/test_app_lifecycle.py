
"""Integration tests for the GATE-X application lifecycle."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock

import httpx
import pytest

from gatex.config import Settings
from gatex.main import create_app

pytest.importorskip("asyncpg")

from gatex.db.pool import DatabasePool  # noqa: E402

TEST_DATABASE_URL = os.getenv("GATEX_TEST_DATABASE_URL")


@pytest.fixture
def database_url() -> str:
    """Return the dedicated PostgreSQL test database URL."""
    if not TEST_DATABASE_URL:
        pytest.skip("GATEX_TEST_DATABASE_URL is not configured")

    return TEST_DATABASE_URL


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
    database_url: str,
) -> None:
    """Verify PostgreSQL initialization and shutdown."""
    settings = Settings(
        database_enabled=True,
        database_url=database_url,
        database_pool_min_size=1,
        database_pool_max_size=3,
    )

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    assert app.state.database_pool is None

    async with app.router.lifespan_context(app):
        pool = app.state.database_pool

        assert isinstance(pool, DatabasePool)
        assert pool.is_initialized
        assert await pool.health_check()

        async with pool.acquire() as connection:
            assert await connection.fetchval(
                "SELECT current_database()"
            ) == "gatex_test"

            assert await connection.fetchval("SELECT 1") == 1

        assert pool.stats()["min_size"] == 1
        assert pool.stats()["max_size"] == 3

    assert not pool.is_initialized
    assert app.state.database_pool is None


async def test_lifecycle_database_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cleanup when database initialization fails."""
    pool = DatabasePool(
        "postgresql://127.0.0.1/gatex_test"
    )

    start_mock = AsyncMock(
        side_effect=RuntimeError("Simulated database startup failure")
    )
    close_mock = AsyncMock()

    monkeypatch.setattr(pool, "start", start_mock)
    monkeypatch.setattr(pool, "close", close_mock)

    monkeypatch.setattr(
        "gatex.db.pool.create_database_pool",
        lambda settings: pool,
    )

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


async def test_lifecycle_database_health_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cleanup when the startup health check fails."""
    pool = DatabasePool(
        "postgresql://127.0.0.1/gatex_test"
    )

    start_mock = AsyncMock()
    health_mock = AsyncMock(return_value=False)
    close_mock = AsyncMock()

    monkeypatch.setattr(pool, "start", start_mock)
    monkeypatch.setattr(pool, "health_check", health_mock)
    monkeypatch.setattr(pool, "close", close_mock)

    monkeypatch.setattr(
        "gatex.db.pool.create_database_pool",
        lambda settings: pool,
    )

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


async def test_lifecycle_external_http_client() -> None:
    """Verify externally supplied clients are not closed by GATE-X."""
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
    database_url: str,
) -> None:
    """Verify repeated application startup and shutdown."""
    settings = Settings(
        database_enabled=True,
        database_url=database_url,
        database_pool_min_size=1,
        database_pool_max_size=2,
    )

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    async with app.router.lifespan_context(app):
        first_pool = app.state.database_pool

        assert first_pool.is_initialized
        assert await first_pool.health_check()

    assert not first_pool.is_initialized
    assert app.state.database_pool is None

    async with app.router.lifespan_context(app):
        second_pool = app.state.database_pool

        assert second_pool is not first_pool
        assert second_pool.is_initialized
        assert await second_pool.health_check()

    assert not second_pool.is_initialized
    assert app.state.database_pool is None


async def test_health_endpoint_during_lifecycle(
    database_url: str,
) -> None:
    """Verify the gateway health endpoint with PostgreSQL enabled."""
    settings = Settings(
        database_enabled=True,
        database_url=database_url,
        database_pool_min_size=1,
        database_pool_max_size=2,
    )

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            response = await client.get("/health")

        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert await app.state.database_pool.health_check()

    assert app.state.database_pool is None
