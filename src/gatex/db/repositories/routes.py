
"""Asynchronous PostgreSQL repository for gateway routes."""

from __future__ import annotations

import math
import re

import asyncpg

from gatex.db.repositories.base import (
    BaseRepository,
    generate_entity_id,
)
from gatex.db.repositories.exceptions import (
    RepositoryConflictError,
    RepositoryNotFoundError,
    RepositoryValidationError,
)
from gatex.db.repositories.snapshots import (
    record_configuration_version,
)
from gatex.models.domain import Route

HTTP_METHOD_PATTERN = re.compile(
    r"^[!#$%&'*+\-.^_`|~0-9A-Z]+$"
)


def _to_route(record: asyncpg.Record) -> Route:
    """Convert a PostgreSQL record into a route domain model."""

    return Route(
        id=record["id"],
        service_id=record["service_id"],
        path_prefix=record["path_prefix"],
        methods=list(record["methods"]),
        required_scope=record["required_scope"],
        rate_limit_per_minute=record["rate_limit_per_minute"],
        timeout_seconds=record["timeout_seconds"],
        strip_prefix=record["strip_prefix"],
        auth_required=record["auth_required"],
        enabled=record["enabled"],
    )


def _normalize_prefix(path_prefix: str) -> str:
    """Normalize and validate a route path prefix."""

    if not isinstance(path_prefix, str):
        raise RepositoryValidationError(
            "Route prefix must be a string"
        )

    if not path_prefix.startswith("/"):
        raise RepositoryValidationError(
            "Route prefix must start with '/'"
        )

    if any(
        character.isspace()
        or ord(character) < 32
        or ord(character) == 127
        for character in path_prefix
    ):
        raise RepositoryValidationError(
            "Route prefix cannot contain whitespace or control characters"
        )

    if "?" in path_prefix or "#" in path_prefix:
        raise RepositoryValidationError(
            "Route prefix cannot contain queries or fragments"
        )

    return path_prefix.rstrip("/") or "/"


def _normalize_methods(methods: list[str]) -> list[str]:
    """Normalize HTTP methods and remove duplicates."""

    if not isinstance(methods, list) or not methods:
        raise RepositoryValidationError(
            "At least one HTTP method is required"
        )

    normalized: list[str] = []

    for method in methods:
        if not isinstance(method, str):
            raise RepositoryValidationError(
                "HTTP methods must be strings"
            )

        value = method.strip().upper()

        if not HTTP_METHOD_PATTERN.fullmatch(value):
            raise RepositoryValidationError(
                f"Invalid HTTP method: {method}"
            )

        if value not in normalized:
            normalized.append(value)

    if "ANY" in normalized or "*" in normalized:
        return ["ANY"]

    return normalized


def _validate_limits(
    rate_limit_per_minute: int,
    timeout_seconds: float,
) -> None:
    """Validate route traffic and timeout settings."""

    if (
        isinstance(rate_limit_per_minute, bool)
        or not isinstance(rate_limit_per_minute, int)
        or not 1 <= rate_limit_per_minute <= 2147483647
    ):
        raise RepositoryValidationError(
            "Rate limit must be a positive PostgreSQL integer"
        )

    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise RepositoryValidationError(
            "Timeout must be a finite positive number"
        )


class RouteRepository(BaseRepository):
    """Manage persistent gateway route configurations."""

    @staticmethod
    async def _ensure_service_exists(
        connection: asyncpg.Connection,
        service_id: str,
    ) -> None:
        """Ensure the referenced service exists."""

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

    @staticmethod
    async def _ensure_no_conflict(
        connection: asyncpg.Connection,
        path_prefix: str,
        methods: list[str],
    ) -> None:
        """Reject conflicting enabled routes."""

        conflicting_id = await connection.fetchval(
            """
            SELECT id
            FROM routes
            WHERE path_prefix = $1
              AND enabled = TRUE
              AND (
                  methods && $2::text[]
                  OR methods && ARRAY['ANY', '*']::text[]
                  OR $2::text[] && ARRAY['ANY', '*']::text[]
              )
            LIMIT 1
            """,
            path_prefix,
            methods,
        )

        if conflicting_id is not None:
            raise RepositoryConflictError(
                f"Conflicting route for prefix: {path_prefix}"
            )

    async def create_route(
        self,
        service_id: str,
        path_prefix: str,
        methods: list[str],
        required_scope: str | None = None,
        rate_limit_per_minute: int = 100,
        timeout_seconds: float = 5.0,
        strip_prefix: bool = False,
        auth_required: bool = True,
        enabled: bool = True,
    ) -> Route:
        """Create a route and record its configuration version."""

        normalized_prefix = _normalize_prefix(path_prefix)
        normalized_methods = _normalize_methods(methods)

        _validate_limits(
            rate_limit_per_minute,
            timeout_seconds,
        )

        route_id = generate_entity_id("rte")

        async with self._write_transaction() as connection:
            await self._ensure_service_exists(
                connection,
                service_id,
            )

            await self._ensure_no_conflict(
                connection,
                normalized_prefix,
                normalized_methods,
            )

            record = await connection.fetchrow(
                """
                INSERT INTO routes (
                    id,
                    service_id,
                    path_prefix,
                    methods,
                    required_scope,
                    rate_limit_per_minute,
                    timeout_seconds,
                    strip_prefix,
                    auth_required,
                    enabled
                )
                VALUES (
                    $1, $2, $3, $4, $5,
                    $6, $7, $8, $9, $10
                )
                RETURNING *
                """,
                route_id,
                service_id,
                normalized_prefix,
                normalized_methods,
                required_scope,
                rate_limit_per_minute,
                timeout_seconds,
                strip_prefix,
                auth_required,
                enabled,
            )

            await record_configuration_version(
                connection,
                "create_route",
            )

            return _to_route(record)

    async def list_routes(
        self,
        service_id: str | None = None,
    ) -> list[Route]:
        """Return all routes or routes belonging to a service."""

        async with self._connection() as connection:
            records = await connection.fetch(
                """
                SELECT *
                FROM routes
                WHERE (
                    $1::text IS NULL
                    OR service_id = $1
                )
                ORDER BY path_prefix, id
                """,
                service_id,
            )

            return [
                _to_route(record)
                for record in records
            ]

    async def get_route(
        self,
        route_id: str,
    ) -> Route | None:
        """Retrieve a route by its identifier."""

        async with self._connection() as connection:
            record = await connection.fetchrow(
                """
                SELECT *
                FROM routes
                WHERE id = $1
                """,
                route_id,
            )

            if record is None:
                return None

            return _to_route(record)

    async def delete_route(
        self,
        route_id: str,
    ) -> bool:
        """Delete a route and record its configuration version."""

        async with self._write_transaction() as connection:
            deleted_id = await connection.fetchval(
                """
                DELETE FROM routes
                WHERE id = $1
                RETURNING id
                """,
                route_id,
            )

            if deleted_id is None:
                return False

            await record_configuration_version(
                connection,
                "delete_route",
            )

            return True
