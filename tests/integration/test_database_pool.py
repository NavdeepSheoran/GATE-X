
"""Integration tests for the GATE-X PostgreSQL connection pool."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from pydantic import ValidationError

pytest.importorskip("asyncpg")

from gatex.config import Settings  # noqa: E402
from gatex.db.pool import DatabasePool, create_database_pool  # noqa: E402

TEST_DATABASE_URL = os.getenv("GATEX_TEST_DATABASE_URL")


@pytest.fixture
def database_url() -> str:
    """Return the dedicated integration testing database URL."""
    if not TEST_DATABASE_URL:
        pytest.skip("GATEX_TEST_DATABASE_URL is not configured")

    return TEST_DATABASE_URL


@pytest_asyncio.fixture
async def pool(database_url: str) -> AsyncIterator[DatabasePool]:
    """Create and clean up an isolated database connection pool."""
    database_pool = DatabasePool(
        database_url=database_url,
        min_size=1,
        max_size=3,
        acquire_timeout=5.0,
    )

    try:
        await database_pool.start()

        async with database_pool.acquire() as connection:
            database_name = await connection.fetchval(
                "SELECT current_database()"
            )

        if database_name != "gatex_test":
            pytest.fail("Integration tests must use gatex_test")

        yield database_pool

    finally:
        await database_pool.close()


async def test_pool_lifecycle(database_url: str) -> None:
    """Verify pool initialization and graceful shutdown."""
    pool = DatabasePool(database_url)

    assert not pool.is_initialized
    assert not await pool.health_check()

    try:
        await pool.start()

        assert pool.is_initialized
        assert await pool.health_check()

        stats = pool.stats()

        assert stats["min_size"] == 2
        assert stats["max_size"] == 10
        assert stats["size"] == 2
        assert stats["idle"] == 2
        assert stats["in_use"] == 0

    finally:
        await pool.close()

    assert not pool.is_initialized
    assert not await pool.health_check()


async def test_pool_factory(database_url: str) -> None:
    """Verify that the pool uses application configuration."""
    settings = Settings(
        database_url=database_url,
        database_pool_min_size=1,
        database_pool_max_size=4,
        database_connect_timeout=10.0,
        database_command_timeout=15.0,
        database_acquire_timeout=2.0,
        database_close_timeout=5.0,
    )

    pool = create_database_pool(settings)

    try:
        await pool.start()

        stats = pool.stats()

        assert stats["min_size"] == 1
        assert stats["max_size"] == 4
        assert await pool.health_check()

    finally:
        await pool.close()


@pytest.mark.parametrize(
    ("min_size", "max_size"),
    [
        (0, 10),
        (-1, 10),
        (5, 2),
        (1, 0),
    ],
)
def test_invalid_pool_sizes(
    min_size: int,
    max_size: int,
) -> None:
    """Reject invalid connection pool sizes."""
    with pytest.raises(ValueError, match="Invalid database pool size"):
        DatabasePool(
            database_url="postgresql://127.0.0.1/gatex_test",
            min_size=min_size,
            max_size=max_size,
        )


@pytest.mark.parametrize(
    "timeout",
    [
        0.0,
        -1.0,
        float("inf"),
        float("-inf"),
        float("nan"),
    ],
)
@pytest.mark.parametrize(
    "field",
    [
        "connect_timeout",
        "command_timeout",
        "acquire_timeout",
        "close_timeout",
    ],
)
def test_invalid_timeouts(field: str, timeout: float) -> None:
    """Reject non-positive and non-finite database timeouts."""
    with pytest.raises(
        ValueError,
        match="Database timeouts must be positive and finite",
    ):
        DatabasePool(
            database_url="postgresql://127.0.0.1/gatex_test",
            **{field: timeout},
        )


def test_invalid_settings_pool_size() -> None:
    """Reject inconsistent pool settings."""
    with pytest.raises(ValidationError):
        Settings(
            database_pool_min_size=10,
            database_pool_max_size=2,
        )


async def test_connection_acquisition(pool: DatabasePool) -> None:
    """Verify SQL execution and automatic connection release."""
    async with pool.acquire() as connection:
        result = await connection.fetchval("SELECT 1")

        assert result == 1
        assert pool.stats()["in_use"] == 1

    assert pool.stats()["in_use"] == 0


async def test_concurrent_connections(pool: DatabasePool) -> None:
    """Verify concurrent database operations respect pool capacity."""

    async def execute_query(value: int) -> int:
        async with pool.acquire() as connection:
            assert pool.stats()["in_use"] <= 3

            await connection.execute("SELECT pg_sleep(0.02)")

            return await connection.fetchval(
                "SELECT $1::INTEGER",
                value,
            )

    results = await asyncio.gather(
        *(execute_query(value) for value in range(12))
    )

    assert results == list(range(12))
    assert pool.stats()["size"] <= 3
    assert pool.stats()["in_use"] == 0


async def test_connection_exhaustion(database_url: str) -> None:
    """Verify acquisition timeout when all connections are occupied."""
    pool = DatabasePool(
        database_url=database_url,
        min_size=1,
        max_size=1,
        acquire_timeout=0.2,
    )

    try:
        await pool.start()

        async with pool.acquire():
            assert pool.stats()["in_use"] == 1

            with pytest.raises(asyncio.TimeoutError):
                async with pool.acquire():
                    pytest.fail("Unexpected additional connection")

        assert pool.stats()["in_use"] == 0
        assert await pool.health_check()

    finally:
        await pool.close()


async def test_release_after_exception(pool: DatabasePool) -> None:
    """Verify connections are released even when operations fail."""
    with pytest.raises(RuntimeError, match="Simulated failure"):
        async with pool.acquire():
            assert pool.stats()["in_use"] == 1

            raise RuntimeError("Simulated failure")

    assert pool.stats()["in_use"] == 0
    assert await pool.health_check()


async def test_transaction_commit(pool: DatabasePool) -> None:
    """Verify successful transactions are committed."""
    async with pool.transaction() as connection:
        await connection.execute(
            """
            CREATE TEMP TABLE pool_commit_test (
                value INTEGER NOT NULL
            ) ON COMMIT PRESERVE ROWS
            """
        )

        await connection.execute(
            "INSERT INTO pool_commit_test VALUES (100)"
        )

    async with pool.acquire() as connection:
        result = await connection.fetchval(
            "SELECT value FROM pool_commit_test"
        )

        assert result == 100

        await connection.execute("DROP TABLE pool_commit_test")


async def test_transaction_rollback(pool: DatabasePool) -> None:
    """Verify failed transactions are automatically rolled back."""
    with pytest.raises(RuntimeError, match="Force rollback"):
        async with pool.transaction() as connection:
            await connection.execute(
                """
                CREATE TEMP TABLE pool_rollback_test (
                    value INTEGER NOT NULL
                )
                """
            )

            await connection.execute(
                "INSERT INTO pool_rollback_test VALUES (200)"
            )

            raise RuntimeError("Force rollback")

    async with pool.acquire() as connection:
        result = await connection.fetchval(
            "SELECT to_regclass('pg_temp.pool_rollback_test')"
        )

        assert result is None

    assert pool.stats()["in_use"] == 0
    assert await pool.health_check()


async def test_idempotent_start_and_close(
    database_url: str,
) -> None:
    """Verify repeated lifecycle calls remain safe."""
    pool = DatabasePool(database_url)

    try:
        await pool.start()

        initial_stats = pool.stats()

        await pool.start()

        assert pool.stats() == initial_stats
        assert pool.is_initialized

    finally:
        await pool.close()

    await pool.close()

    assert not pool.is_initialized


async def test_pool_restart(database_url: str) -> None:
    """Verify the connection pool can restart after shutdown."""
    pool = DatabasePool(database_url)

    try:
        await pool.start()
        await pool.close()

        assert not pool.is_initialized

        await pool.start()

        assert pool.is_initialized
        assert await pool.health_check()

    finally:
        await pool.close()


async def test_acquire_before_start() -> None:
    """Reject connection acquisition before initialization."""
    pool = DatabasePool(
        "postgresql://127.0.0.1/gatex_test"
    )

    with pytest.raises(RuntimeError, match="not initialized"):
        async with pool.acquire():
            pytest.fail("Uninitialized pool returned a connection")


def test_stats_before_start() -> None:
    """Reject statistics requests before initialization."""
    pool = DatabasePool(
        "postgresql://127.0.0.1/gatex_test"
    )

    with pytest.raises(RuntimeError, match="not initialized"):
        pool.stats()
