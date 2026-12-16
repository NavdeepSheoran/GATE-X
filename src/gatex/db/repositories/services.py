
"""Asynchronous PostgreSQL repository for gateway services."""

from __future__ import annotations

import asyncpg

from gatex.db.repositories.base import (
    BaseRepository,
    generate_entity_id,
)
from gatex.db.repositories.exceptions import (
    RepositoryValidationError,
)
from gatex.db.repositories.snapshots import (
    record_configuration_version,
)
from gatex.models.domain import Service


def _to_service(record: asyncpg.Record) -> Service:
    """Convert a PostgreSQL record into a service domain model."""

    return Service(
        id=record["id"],
        name=record["name"],
        description=record["description"],
        enabled=record["enabled"],
        created_at=record["created_at"],
    )


def _validate_name(name: str) -> None:
    """Validate a service name."""

    if not isinstance(name, str) or not 1 <= len(name) <= 100:
        raise RepositoryValidationError(
            "Service name must contain between 1 and 100 characters"
        )

    if not name.strip():
        raise RepositoryValidationError(
            "Service name cannot be blank"
        )


class ServiceRepository(BaseRepository):
    """Manage persistent gateway service configurations."""

    async def create_service(
        self,
        name: str,
        description: str = "",
        enabled: bool = True,
    ) -> Service:
        """Create a service and record its configuration version."""

        _validate_name(name)

        service_id = generate_entity_id("svc")

        async with self._write_transaction() as connection:
            record = await connection.fetchrow(
                """
                INSERT INTO services (
                    id,
                    name,
                    description,
                    enabled
                )
                VALUES ($1, $2, $3, $4)
                RETURNING
                    id,
                    name,
                    description,
                    enabled,
                    created_at
                """,
                service_id,
                name,
                description,
                enabled,
            )

            await record_configuration_version(
                connection,
                "create_service",
            )

            return _to_service(record)

    async def list_services(self) -> list[Service]:
        """Return all persistent services."""

        async with self._connection() as connection:
            records = await connection.fetch(
                """
                SELECT
                    id,
                    name,
                    description,
                    enabled,
                    created_at
                FROM services
                ORDER BY created_at, id
                """
            )

            return [
                _to_service(record)
                for record in records
            ]

    async def get_service(
        self,
        service_id: str,
    ) -> Service | None:
        """Retrieve a service by its identifier."""

        async with self._connection() as connection:
            record = await connection.fetchrow(
                """
                SELECT
                    id,
                    name,
                    description,
                    enabled,
                    created_at
                FROM services
                WHERE id = $1
                """,
                service_id,
            )

            if record is None:
                return None

            return _to_service(record)

    async def update_service(
        self,
        service_id: str,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> Service | None:
        """Update an existing service atomically."""

        if name is not None:
            _validate_name(name)

        async with self._write_transaction() as connection:
            record = await connection.fetchrow(
                """
                UPDATE services
                SET
                    name = COALESCE($2, name),
                    description = COALESCE($3, description),
                    enabled = COALESCE($4, enabled)
                WHERE id = $1
                RETURNING
                    id,
                    name,
                    description,
                    enabled,
                    created_at
                """,
                service_id,
                name,
                description,
                enabled,
            )

            if record is None:
                return None

            await record_configuration_version(
                connection,
                "update_service",
            )

            return _to_service(record)

    async def delete_service(
        self,
        service_id: str,
    ) -> bool:
        """Delete a service and its dependent configuration."""

        async with self._write_transaction() as connection:
            deleted_id = await connection.fetchval(
                """
                DELETE FROM services
                WHERE id = $1
                RETURNING id
                """,
                service_id,
            )

            if deleted_id is None:
                return False

            await record_configuration_version(
                connection,
                "delete_service",
            )

            return True
