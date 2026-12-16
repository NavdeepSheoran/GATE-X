
"""Shared infrastructure for asynchronous PostgreSQL repositories."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg

from gatex.db.pool import DatabasePool
from gatex.db.repositories.exceptions import (
    ConfigurationVersionError,
    RepositoryConflictError,
    RepositoryUnavailableError,
    RepositoryValidationError,
)

# Shared by all configuration writers.
# Separate from the database migration advisory lock.
CONFIGURATION_WRITE_LOCK_ID = 719482602


def generate_entity_id(prefix: str) -> str:
    """Generate an entity identifier compatible with existing models."""
    return f"{prefix}_{uuid4().hex[:10]}"


class BaseRepository:
    """Provide shared connection and transaction management."""

    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def _connection(
        self,
    ) -> AsyncIterator[asyncpg.Connection]:
        """Acquire a connection for repository read operations."""
        if not self._pool.is_initialized:
            raise RepositoryUnavailableError(
                "Database connection pool is not initialized"
            )

        try:
            async with self._pool.acquire() as connection:
                yield connection

        except (
            asyncpg.PostgresConnectionError,
            asyncpg.InterfaceError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            raise RepositoryUnavailableError(
                "Database connection is unavailable"
            ) from exc

    @asynccontextmanager
    async def _write_transaction(
        self,
    ) -> AsyncIterator[asyncpg.Connection]:
        """Serialize configuration writes within a database transaction."""
        if not self._pool.is_initialized:
            raise RepositoryUnavailableError(
                "Database connection pool is not initialized"
            )

        try:
            async with self._pool.transaction() as connection:
                await connection.execute(
                    "SELECT pg_advisory_xact_lock($1::bigint)",
                    CONFIGURATION_WRITE_LOCK_ID,
                )

                yield connection

        except asyncpg.UniqueViolationError as exc:
            raise RepositoryConflictError(
                "Configuration conflicts with an existing record"
            ) from exc

        except (
            asyncpg.CheckViolationError,
            asyncpg.NotNullViolationError,
            asyncpg.ForeignKeyViolationError,
        ) as exc:
            raise RepositoryValidationError(
                "Configuration violates database constraints"
            ) from exc

        except (
            asyncpg.PostgresConnectionError,
            asyncpg.InterfaceError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            raise RepositoryUnavailableError(
                "Database transaction is unavailable"
            ) from exc

    @staticmethod
    async def _current_version(
        connection: asyncpg.Connection,
    ) -> int:
        """Read the latest committed configuration version."""
        version = await connection.fetchval(
            "SELECT MAX(version) FROM config_versions"
        )

        if version is None or version < 1:
            raise ConfigurationVersionError(
                "Configuration version history is missing or invalid"
            )

        return int(version)

    async def get_current_version(self) -> int:
        """Return the current persistent configuration version."""
        async with self._connection() as connection:
            return await self._current_version(connection)
