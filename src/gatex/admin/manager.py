"""Persistent configuration coordination and safe runtime publication."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol, TypeVar

from gatex.models.domain import (
    ApiKeyRecord,
    ConfigSnapshot,
    Route,
    Service,
    Upstream,
)

T = TypeVar("T")


class ConfigurationUnavailableError(RuntimeError):
    """Raised when runtime configuration cannot safely be used."""


class ConfigurationPublicationError(ConfigurationUnavailableError):
    """Raised when persistent configuration cannot be published."""


class SnapshotPublisher(Protocol):
    """Contract for publishing runtime configuration snapshots."""

    def publish_snapshot(self, snapshot: ConfigSnapshot) -> None:
        """Publish a complete configuration snapshot."""
        ...

    def mark_unavailable(self) -> None:
        """Prevent requests from using potentially stale configuration."""
        ...


class SnapshotLoader(Protocol):
    """Contract for loading persistent configuration."""

    async def load_snapshot(self) -> ConfigSnapshot:
        """Load the current persistent configuration."""
        ...


class ConfigurationManager:
    """Serialize persistent writes and coordinate snapshot publication."""

    def __init__(
        self,
        repository: SnapshotLoader,
        publisher: SnapshotPublisher,
    ) -> None:
        self._repository = repository
        self._publisher = publisher
        self._lock = asyncio.Lock()
        self._initialized = False
        self._available = False
        self._version = 0

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def version(self) -> int:
        return self._version

    def _mark_unavailable(self) -> None:
        self._available = False
        self._publisher.mark_unavailable()

    async def _refresh_locked(self) -> ConfigSnapshot:
        """Load and publish configuration while holding the manager lock."""
        self._mark_unavailable()

        try:
            snapshot = await self._repository.load_snapshot()

            if type(snapshot.version) is not int or snapshot.version < 1:
                raise ConfigurationPublicationError("Invalid configuration snapshot version")

            if snapshot.version < self._version:
                raise ConfigurationPublicationError("Configuration version moved backwards")

            self._publisher.publish_snapshot(snapshot)

        except asyncio.CancelledError:
            self._mark_unavailable()
            raise

        except ConfigurationPublicationError:
            self._mark_unavailable()
            raise

        except Exception as exc:
            self._mark_unavailable()
            raise ConfigurationPublicationError(
                "Unable to publish persistent configuration"
            ) from exc

        self._version = snapshot.version
        self._initialized = True
        self._available = True

        return snapshot

    async def initialize(self) -> ConfigSnapshot:
        """Load persistent configuration before accepting requests."""
        async with self._lock:
            return await self._refresh_locked()

    async def refresh(self) -> ConfigSnapshot:
        """Reload persistent configuration and restore availability."""
        async with self._lock:
            return await self._refresh_locked()

    async def execute_read(
        self,
        operation: Callable[[], Awaitable[T]],
    ) -> T:
        """Execute a read against an available configuration."""

        async with self._lock:
            if not self._initialized or not self._available:
                raise ConfigurationUnavailableError("Persistent configuration is unavailable")

            return await operation()

    async def execute_write(
        self,
        operation: Callable[[], Awaitable[T]],
    ) -> T:
        """Execute a persistent write and publish the resulting snapshot."""
        async with self._lock:
            if not self._initialized or not self._available:
                raise ConfigurationUnavailableError("Persistent configuration is unavailable")

            self._mark_unavailable()

            try:
                result = await operation()

            except asyncio.CancelledError:
                self._mark_unavailable()
                raise

            except Exception:
                # A failed operation may have an uncertain commit outcome.
                # Reload the database before allowing traffic again.
                try:
                    await self._refresh_locked()
                except ConfigurationPublicationError:
                    self._mark_unavailable()

                raise

            await self._refresh_locked()

            return result

    async def shutdown(self) -> None:
        """Disable configuration access during application shutdown."""
        async with self._lock:
            self._mark_unavailable()
            self._initialized = False


class PersistentRepository(Protocol):
    """Persistent repository operations required by the admin backend."""

    async def load_snapshot(self) -> ConfigSnapshot: ...

    @property
    def services(self) -> "ServiceOperations": ...

    @property
    def routes(self) -> "RouteOperations": ...

    @property
    def upstreams(self) -> "UpstreamOperations": ...

    @property
    def api_keys(self) -> "ApiKeyOperations": ...


class ServiceOperations(Protocol):
    """Persistent service operations."""

    async def create_service(
        self,
        name: str,
        description: str = "",
        enabled: bool = True,
    ) -> Service: ...

    async def list_services(self) -> list[Service]: ...

    async def update_service(
        self,
        service_id: str,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> Service | None: ...

    async def delete_service(self, service_id: str) -> bool: ...


class RouteOperations(Protocol):
    """Persistent route operations."""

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
    ) -> Route: ...


class UpstreamOperations(Protocol):
    """Persistent upstream operations."""

    async def create_upstream(
        self,
        service_id: str,
        url: str,
        weight: int = 1,
        health_path: str = "/health",
        enabled: bool = True,
    ) -> Upstream: ...


class ApiKeyOperations(Protocol):
    """Persistent API key operations."""

    async def create_api_key(
        self,
        name: str,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKeyRecord, str]: ...

    async def revoke_api_key(self, key_id: str) -> bool: ...


class PersistentConfigurationBackend:
    """Implement administrative operations using PostgreSQL repositories."""

    def __init__(
        self,
        repository: PersistentRepository,
        manager: ConfigurationManager,
    ) -> None:
        self._repository = repository
        self._manager = manager

    async def create_service(
        self,
        name: str,
        description: str = "",
        enabled: bool = True,
    ) -> Service:
        return await self._manager.execute_write(
            lambda: self._repository.services.create_service(
                name=name,
                description=description,
                enabled=enabled,
            )
        )

    async def list_services(self) -> list[Service]:
        return await self._manager.execute_read(self._repository.services.list_services)

    async def update_service(
        self,
        service_id: str,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> Service | None:
        return await self._manager.execute_write(
            lambda: self._repository.services.update_service(
                service_id=service_id,
                name=name,
                description=description,
                enabled=enabled,
            )
        )

    async def delete_service(self, service_id: str) -> bool:
        return await self._manager.execute_write(
            lambda: self._repository.services.delete_service(
                service_id=service_id,
            )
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
        return await self._manager.execute_write(
            lambda: self._repository.routes.create_route(
                service_id=service_id,
                path_prefix=path_prefix,
                methods=methods,
                required_scope=required_scope,
                rate_limit_per_minute=rate_limit_per_minute,
                timeout_seconds=timeout_seconds,
                strip_prefix=strip_prefix,
                auth_required=auth_required,
                enabled=enabled,
            )
        )

    async def create_upstream(
        self,
        service_id: str,
        url: str,
        weight: int = 1,
        health_path: str = "/health",
        enabled: bool = True,
    ) -> Upstream:
        return await self._manager.execute_write(
            lambda: self._repository.upstreams.create_upstream(
                service_id=service_id,
                url=url,
                weight=weight,
                health_path=health_path,
                enabled=enabled,
            )
        )

    async def create_api_key(
        self,
        name: str,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        return await self._manager.execute_write(
            lambda: self._repository.api_keys.create_api_key(
                name=name,
                scopes=scopes,
                expires_at=expires_at,
            )
        )

    async def revoke_api_key(self, key_id: str) -> bool:
        return await self._manager.execute_write(
            lambda: self._repository.api_keys.revoke_api_key(
                key_id=key_id,
            )
        )
