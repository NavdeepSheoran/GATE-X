"""Asynchronous PostgreSQL repository for gateway upstreams."""

from __future__ import annotations

from urllib.parse import urlparse

import asyncpg

from gatex.core.security import validate_upstream_url
from gatex.db.pool import DatabasePool
from gatex.db.repositories.base import (
    BaseRepository,
    generate_entity_id,
)
from gatex.db.repositories.exceptions import (
    RepositoryNotFoundError,
    RepositoryValidationError,
)
from gatex.db.repositories.snapshots import (
    record_configuration_version,
)
from gatex.models.domain import Upstream


def _to_upstream(record: asyncpg.Record) -> Upstream:
    """Convert a PostgreSQL record into an upstream model."""

    return Upstream(
        id=record["id"],
        service_id=record["service_id"],
        url=record["url"],
        weight=record["weight"],
        health_path=record["health_path"],
        healthy=True,
        enabled=record["enabled"],
    )


def _validate_weight(weight: int) -> None:
    """Validate upstream load-balancing weight."""

    if (
        isinstance(weight, bool)
        or not isinstance(weight, int)
        or not 1 <= weight <= 100
    ):
        raise RepositoryValidationError(
            "Upstream weight must be an integer between 1 and 100"
        )


def _validate_health_path(health_path: str) -> str:
    """Validate a relative upstream health-check path."""

    if not isinstance(health_path, str):
        raise RepositoryValidationError(
            "Health path must be a string"
        )

    if not health_path.startswith("/"):
        raise RepositoryValidationError(
            "Health path must start with '/'"
        )

    if health_path.startswith("//"):
        raise RepositoryValidationError(
            "Health path cannot reference another host"
        )

    if any(
        character.isspace()
        or ord(character) < 32
        or ord(character) == 127
        for character in health_path
    ):
        raise RepositoryValidationError(
            "Health path cannot contain whitespace or control characters"
        )

    if any(character in health_path for character in ("?", "#", "\\")):
        raise RepositoryValidationError(
            "Health path cannot contain queries, fragments or backslashes"
        )

    return health_path


def _validate_url(
    url: str,
    allowed_hosts: set[str],
) -> str:
    """Validate an upstream URL using the configured host allowlist."""

    if not isinstance(url, str) or not url:
        raise RepositoryValidationError(
            "Upstream URL must be a non-empty string"
        )

    if any(
        character.isspace()
        or ord(character) < 32
        or ord(character) == 127
        for character in url
    ):
        raise RepositoryValidationError(
            "Upstream URL cannot contain whitespace or control characters"
        )

    if any(character in url for character in ("?", "#", "\\")):
        raise RepositoryValidationError(
            "Upstream URL cannot contain queries, fragments or backslashes"
        )

    try:
        parsed = urlparse(url)

        if parsed.username is not None or parsed.password is not None:
            raise ValueError(
                "Upstream URL must not embed credentials"
            )

        port = parsed.port

        if port is not None and not 1 <= port <= 65535:
            raise ValueError(
                "Upstream port must be between 1 and 65535"
            )

        return validate_upstream_url(
            url,
            allowed_hosts,
        )

    except ValueError as exc:
        raise RepositoryValidationError(str(exc)) from exc


class UpstreamRepository(BaseRepository):
    """Persistent upstream configuration management."""

    def __init__(
        self,
        pool: DatabasePool,
        allowed_hosts: set[str],
    ) -> None:
        super().__init__(pool)

        self._allowed_hosts = {
            host.strip().lower()
            for host in allowed_hosts
            if host.strip()
        }

    @staticmethod
    async def _ensure_service_exists(
        connection: asyncpg.Connection,
        service_id: str,
    ) -> None:
        """Ensure the upstream belongs to an existing service."""

        exists = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM services
                WHERE id = $1
            )
            """,
            service_id,
        )

        if not exists:
            raise RepositoryNotFoundError(
                f"Service not found: {service_id}"
            )

    async def create_upstream(
        self,
        service_id: str,
        url: str,
        weight: int = 1,
        health_path: str = "/health",
        enabled: bool = True,
    ) -> Upstream:
        """Create an upstream and record its configuration version."""

        normalized_url = _validate_url(
            url,
            self._allowed_hosts,
        )

        _validate_weight(weight)

        normalized_health_path = _validate_health_path(
            health_path
        )

        upstream_id = generate_entity_id("ups")

        async with self._write_transaction() as connection:
            await self._ensure_service_exists(
                connection,
                service_id,
            )

            record = await connection.fetchrow(
                """
                INSERT INTO upstreams (
                    id,
                    service_id,
                    url,
                    weight,
                    health_path,
                    enabled
                )
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING *
                """,
                upstream_id,
                service_id,
                normalized_url,
                weight,
                normalized_health_path,
                enabled,
            )

            await record_configuration_version(
                connection,
                "create_upstream",
            )

            return _to_upstream(record)

    async def list_upstreams(
        self,
        service_id: str | None = None,
    ) -> list[Upstream]:
        """List all upstreams or filter them by service."""

        async with self._connection() as connection:
            records = await connection.fetch(
                """
                SELECT *
                FROM upstreams
                WHERE (
                    $1::text IS NULL
                    OR service_id = $1
                )
                ORDER BY service_id, id
                """,
                service_id,
            )

            return [
                _to_upstream(record)
                for record in records
            ]

    async def get_upstream(
        self,
        upstream_id: str,
    ) -> Upstream | None:
        """Retrieve an upstream by its unique identifier."""

        async with self._connection() as connection:
            record = await connection.fetchrow(
                """
                SELECT *
                FROM upstreams
                WHERE id = $1
                """,
                upstream_id,
            )

            if record is None:
                return None

            return _to_upstream(record)

    async def update_upstream(
        self,
        upstream_id: str,
        url: str | None = None,
        weight: int | None = None,
        health_path: str | None = None,
        enabled: bool | None = None,
    ) -> Upstream | None:
        """Update persistent upstream configuration."""

        normalized_url = None
        normalized_health_path = None

        if url is not None:
            normalized_url = _validate_url(
                url,
                self._allowed_hosts,
            )

        if weight is not None:
            _validate_weight(weight)

        if health_path is not None:
            normalized_health_path = _validate_health_path(
                health_path
            )

        async with self._write_transaction() as connection:
            record = await connection.fetchrow(
                """
                UPDATE upstreams
                SET
                    url = COALESCE($2, url),
                    weight = COALESCE($3, weight),
                    health_path = COALESCE($4, health_path),
                    enabled = COALESCE($5, enabled)
                WHERE id = $1
                RETURNING *
                """,
                upstream_id,
                normalized_url,
                weight,
                normalized_health_path,
                enabled,
            )

            if record is None:
                return None

            await record_configuration_version(
                connection,
                "update_upstream",
            )

            return _to_upstream(record)

    async def delete_upstream(
        self,
        upstream_id: str,
    ) -> bool:
        """Delete an upstream and record its configuration version."""

        async with self._write_transaction() as connection:
            deleted_id = await connection.fetchval(
                """
                DELETE FROM upstreams
                WHERE id = $1
                RETURNING id
                """,
                upstream_id,
            )

            if deleted_id is None:
                return False

            await record_configuration_version(
                connection,
                "delete_upstream",
            )

            return True