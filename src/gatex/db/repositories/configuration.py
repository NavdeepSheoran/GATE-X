"""Unified persistent configuration repository for GATE-X."""

from __future__ import annotations

import json
from typing import Any

from gatex.db.pool import DatabasePool
from gatex.db.repositories.api_keys import (
    ApiKeyRepository,
    _to_api_key,
)
from gatex.db.repositories.base import BaseRepository
from gatex.db.repositories.exceptions import (
    ConfigurationVersionError,
    RepositoryIntegrityError,
    RepositoryValidationError,
)
from gatex.db.repositories.routes import (
    RouteRepository,
    _to_route,
)
from gatex.db.repositories.services import (
    ServiceRepository,
    _to_service,
)
from gatex.db.repositories.snapshots import (
    build_configuration_snapshot,
)
from gatex.db.repositories.upstreams import (
    UpstreamRepository,
    _to_upstream,
)
from gatex.models.domain import ConfigSnapshot


class ConfigurationRepository(BaseRepository):
    """Coordinate persistent configuration repositories."""

    def __init__(
        self,
        pool: DatabasePool,
        key_pepper: str,
        allowed_hosts: set[str],
    ) -> None:
        super().__init__(pool)

        self.services = ServiceRepository(pool)

        self.routes = RouteRepository(pool)

        self.upstreams = UpstreamRepository(
            pool,
            allowed_hosts=allowed_hosts,
        )

        self.api_keys = ApiKeyRepository(
            pool,
            key_pepper=key_pepper,
        )

    async def load_snapshot(self) -> ConfigSnapshot:
        """Load a consistent internal runtime configuration."""

        async with (
            self._connection() as connection,
            connection.transaction(
                isolation="repeatable_read",
                readonly=True,
            ),
        ):
            version = await self._current_version(
                connection
            )

            service_records = await connection.fetch(
                """
                SELECT
                    id,
                    name,
                    description,
                    enabled,
                    created_at
                FROM services
                ORDER BY id
                """
            )

            route_records = await connection.fetch(
                """
                SELECT *
                FROM routes
                ORDER BY id
                """
            )

            upstream_records = await connection.fetch(
                """
                SELECT *
                FROM upstreams
                ORDER BY id
                """
            )

            api_key_records = await connection.fetch(
                """
                SELECT *
                FROM api_keys
                ORDER BY id
                """
            )

            snapshot = ConfigSnapshot(
                version=version,
                services={
                    record["id"]: _to_service(record)
                    for record in service_records
                },
                routes={
                    record["id"]: _to_route(record)
                    for record in route_records
                },
                upstreams={
                    record["id"]: _to_upstream(record)
                    for record in upstream_records
                },
                api_keys={
                    record["id"]: _to_api_key(record)
                    for record in api_key_records
                },
            )

            self._validate_snapshot(snapshot)

            return snapshot

    @staticmethod
    def _validate_snapshot(
        snapshot: ConfigSnapshot,
    ) -> None:
        """Validate configuration relationships."""

        if snapshot.version < 1:
            raise ConfigurationVersionError(
                "Invalid configuration snapshot version"
            )

        for route in snapshot.routes.values():
            if route.service_id not in snapshot.services:
                raise RepositoryIntegrityError(
                    f"Route {route.id} references a missing service"
                )

        for upstream in snapshot.upstreams.values():
            if upstream.service_id not in snapshot.services:
                raise RepositoryIntegrityError(
                    f"Upstream {upstream.id} references a missing service"
                )

    async def load_snapshot_if_changed(
        self,
        known_version: int,
    ) -> ConfigSnapshot | None:
        """Load a new snapshot only when the version changes."""

        if (
            isinstance(known_version, bool)
            or not isinstance(known_version, int)
            or known_version < 0
        ):
            raise RepositoryValidationError(
                "Known configuration version must be a non-negative integer"
            )

        current_version = await self.get_current_version()

        if current_version < known_version:
            raise ConfigurationVersionError(
                "Persistent configuration version moved backwards"
            )

        if current_version == known_version:
            return None

        snapshot = await self.load_snapshot()

        if snapshot.version < current_version:
            raise ConfigurationVersionError(
                "Configuration version changed unexpectedly during loading"
            )

        return snapshot

    async def load_public_snapshot(
        self,
    ) -> dict[str, Any]:
        """Load configuration without internal credential hashes."""

        async with (
            self._connection() as connection,
            connection.transaction(
                isolation="repeatable_read",
                readonly=True,
            ),
        ):
            version = await self._current_version(
                connection
            )

            return await build_configuration_snapshot(
                connection,
                version,
            )

    async def get_version_snapshot(
        self,
        version: int,
    ) -> dict[str, Any] | None:
        """Retrieve a historical configuration snapshot."""

        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or not 1 <= version <= 9223372036854775807
        ):
            raise RepositoryValidationError(
                "Configuration version must be a positive PostgreSQL bigint"
            )

        async with self._connection() as connection:
            record = await connection.fetchrow(
                """
                SELECT version, snapshot
                FROM config_versions
                WHERE version = $1
                """,
                version,
            )

            if record is None:
                return None

            try:
                snapshot = json.loads(
                    record["snapshot"]
                )
            except (TypeError, ValueError) as exc:
                raise RepositoryIntegrityError(
                    "Historical configuration contains invalid JSON"
                ) from exc

            if not isinstance(snapshot, dict):
                raise RepositoryIntegrityError(
                    "Historical configuration must be an object"
                )

            if (
                type(snapshot.get("version")) is not int
                or snapshot["version"] != version
            ):
                raise ConfigurationVersionError(
                    "Historical configuration version mismatch"
                )

            for field in (
                "services",
                "routes",
                "upstreams",
                "api_keys",
            ):
                if not isinstance(
                    snapshot.get(field),
                    dict,
                ):
                    raise RepositoryIntegrityError(
                        f"Invalid historical configuration field: {field}"
                    )

            # Historical snapshots must never expose credential hashes.
            for key in snapshot["api_keys"].values():
                if not isinstance(key, dict):
                    raise RepositoryIntegrityError(
                        "Invalid historical API key record"
                    )

                if any(
                    field in key
                    for field in (
                        "key_hash",
                        "raw_key",
                        "api_key",
                        "pepper",
                        "key_pepper",
                    )
                ):
                    raise RepositoryIntegrityError(
                        "Historical configuration contains sensitive fields"
                    )

            return snapshot

    async def list_versions(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return paginated configuration version metadata."""

        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 1000
        ):
            raise RepositoryValidationError(
                "Version history limit must be between 1 and 1000"
            )

        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= 9223372036854775807
        ):
            raise RepositoryValidationError(
                "Version history offset must be a non-negative bigint"
            )

        async with self._connection() as connection:
            records = await connection.fetch(
                """
                SELECT
                    version,
                    operation,
                    created_at
                FROM config_versions
                ORDER BY version DESC
                LIMIT $1
                OFFSET $2
                """,
                limit,
                offset,
            )

            return [
                dict(record)
                for record in records
            ]

    async def health_check(self) -> bool:
        """Check database connectivity and configuration history."""

        if not await self._pool.health_check():
            return False

        try:
            await self.get_current_version()
        except ConfigurationVersionError:
            return False

        return True
    