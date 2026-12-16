"""Configuration backend contracts and in-memory implementation."""

from datetime import datetime
from typing import Protocol

from gatex.admin.store import ConfigStore
from gatex.models.domain import ApiKeyRecord, Route, Service, Upstream


class ConfigurationBackend(Protocol):
    """Asynchronous contract for administrative configuration operations."""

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

    async def create_upstream(
        self,
        service_id: str,
        url: str,
        weight: int = 1,
        health_path: str = "/health",
        enabled: bool = True,
    ) -> Upstream: ...

    async def create_api_key(
        self,
        name: str,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKeyRecord, str]: ...

    async def revoke_api_key(self, key_id: str) -> bool: ...


class InMemoryConfigurationBackend:
    """Adapt the existing configuration store to the async contract."""

    def __init__(self, store: ConfigStore) -> None:
        self._store = store

    def is_bound_to(self, store: object) -> bool:
        """Verify that this backend uses the active configuration store."""
        return self._store is store

    async def create_service(
        self,
        name: str,
        description: str = "",
        enabled: bool = True,
    ) -> Service:
        return self._store.create_service(
            name=name,
            description=description,
            enabled=enabled,
        )

    async def list_services(self) -> list[Service]:
        return self._store.list_services()

    async def update_service(
        self,
        service_id: str,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> Service | None:
        return self._store.update_service(
            service_id=service_id,
            name=name,
            description=description,
            enabled=enabled,
        )

    async def delete_service(self, service_id: str) -> bool:
        return self._store.delete_service(service_id)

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
        return self._store.create_route(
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

    async def create_upstream(
        self,
        service_id: str,
        url: str,
        weight: int = 1,
        health_path: str = "/health",
        enabled: bool = True,
    ) -> Upstream:
        return self._store.create_upstream(
            service_id=service_id,
            url=url,
            weight=weight,
            health_path=health_path,
            enabled=enabled,
        )

    async def create_api_key(
        self,
        name: str,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        return self._store.create_api_key(
            name=name,
            scopes=scopes,
            expires_at=expires_at,
        )

    async def revoke_api_key(self, key_id: str) -> bool:
        return self._store.revoke_api_key(key_id)
