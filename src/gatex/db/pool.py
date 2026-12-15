
"""Asynchronous PostgreSQL connection pooling for GATE-X."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from gatex.config import Settings

logger = logging.getLogger(__name__)


class DatabasePool:
    """Manage the lifecycle of a reusable PostgreSQL connection pool."""

    def __init__(
        self,
        database_url: str,
        min_size: int = 2,
        max_size: int = 10,
        connect_timeout: float = 10.0,
        command_timeout: float = 30.0,
        acquire_timeout: float = 5.0,
        close_timeout: float = 10.0,
    ) -> None:
        if not 1 <= min_size <= max_size:
            raise ValueError("Invalid database pool size")

        timeouts = (
            connect_timeout,
            command_timeout,
            acquire_timeout,
            close_timeout,
        )

        if any(
            not math.isfinite(timeout) or timeout <= 0
            for timeout in timeouts
        ):
            raise ValueError("Database timeouts must be positive and finite")

        self._database_url = database_url
        self._min_size = min_size
        self._max_size = max_size
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._acquire_timeout = acquire_timeout
        self._close_timeout = close_timeout

        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    @property
    def is_initialized(self) -> bool:
        """Return whether the connection pool is initialized."""
        return self._pool is not None

    async def start(self) -> None:
        """Initialize the PostgreSQL connection pool."""
        async with self._lock:
            if self._pool is not None:
                return

            self._pool = await asyncio.wait_for(
                asyncpg.create_pool(
                    dsn=self._database_url,
                    min_size=self._min_size,
                    max_size=self._max_size,
                    timeout=self._connect_timeout,
                    command_timeout=self._command_timeout,
                    max_inactive_connection_lifetime=300.0,
                ),
                timeout=self._connect_timeout,
            )

            logger.info(
                "PostgreSQL pool initialized: min=%d max=%d",
                self._min_size,
                self._max_size,
            )

    def _require_pool(self) -> asyncpg.Pool:
        """Return the active pool or raise an error."""
        if self._pool is None:
            raise RuntimeError(
                "Database connection pool is not initialized"
            )

        return self._pool

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Acquire and automatically release a database connection."""
        pool = self._require_pool()

        async with pool.acquire(
            timeout=self._acquire_timeout,
        ) as connection:
            yield connection

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        """Execute database operations inside a transaction."""
        async with self.acquire() as connection, connection.transaction():
            yield connection

    async def health_check(self) -> bool:
        """Check whether PostgreSQL is responding."""
        if not self.is_initialized:
            return False

        try:
            async with self.acquire() as connection:
                result = await connection.fetchval(
                    "SELECT 1",
                    timeout=self._acquire_timeout,
                )

            return result == 1

        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            logger.warning(
                "PostgreSQL health check failed: %s",
                type(exc).__name__,
            )
            return False

    def stats(self) -> dict[str, int]:
        """Return connection pool utilization statistics."""
        pool = self._require_pool()

        size = pool.get_size()
        idle = pool.get_idle_size()

        return {
            "min_size": pool.get_min_size(),
            "max_size": pool.get_max_size(),
            "size": size,
            "idle": idle,
            "in_use": size - idle,
        }

    async def close(self) -> None:
        """Gracefully close the PostgreSQL connection pool."""
        async with self._lock:
            pool = self._pool

            if pool is None:
                return

            self._pool = None

            try:
                await asyncio.wait_for(
                    pool.close(),
                    timeout=self._close_timeout,
                )

            except asyncio.TimeoutError:
                logger.warning(
                    "PostgreSQL pool close timed out; terminating"
                )
                pool.terminate()

            logger.info("PostgreSQL connection pool closed")


def create_database_pool(settings: Settings) -> DatabasePool:
    """Create a database pool from application settings."""
    return DatabasePool(
        database_url=settings.database_url,
        min_size=settings.database_pool_min_size,
        max_size=settings.database_pool_max_size,
        connect_timeout=settings.database_connect_timeout,
        command_timeout=settings.database_command_timeout,
        acquire_timeout=settings.database_acquire_timeout,
        close_timeout=settings.database_close_timeout,
    )
