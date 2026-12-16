"""Versioned in-memory configuration snapshot store with validation and key cache."""

import threading
import time
import uuid
from datetime import datetime, timezone

from gatex.core.security import generate_api_key, hash_api_key, validate_upstream_url
from gatex.models.domain import ApiKeyRecord, ConfigSnapshot, Route, Service, Upstream


class ConfigStore:
    """Manages versioned ConfigSnapshot atomically; invalid updates preserve last good state."""

    def __init__(
        self,
        key_pepper: str,
        allowed_hosts: set[str],
        key_cache_ttl_seconds: int = 5,
    ) -> None:
        self._lock = threading.Lock()
        self._snapshot = ConfigSnapshot(version=1)
        self._key_pepper = key_pepper
        self._allowed_hosts = allowed_hosts
        self._key_cache_ttl = key_cache_ttl_seconds
        # Cache maps key_hash -> (ApiKeyRecord | None, expires_at_monotonic)
        self._key_cache: dict[str, tuple[ApiKeyRecord | None, float]] = {}

    def snapshot(self) -> ConfigSnapshot:
        with self._lock:
            return self._snapshot

    def _bump_version(self) -> None:
        self._snapshot.version += 1

    # --- Services ---
    def create_service(self, name: str, description: str = "", enabled: bool = True) -> Service:
        with self._lock:
            for existing in self._snapshot.services.values():
                if existing.name == name:
                    raise ValueError(f"Service with name {name!r} already exists")
            svc = Service(
                id=f"svc_{uuid.uuid4().hex[:10]}",
                name=name,
                description=description,
                enabled=enabled,
            )
            self._snapshot.services[svc.id] = svc
            self._bump_version()
            return svc

    def list_services(self) -> list[Service]:
        with self._lock:
            return list(self._snapshot.services.values())

    def get_service(self, service_id: str) -> Service | None:
        with self._lock:
            return self._snapshot.services.get(service_id)

    def update_service(
        self,
        service_id: str,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> Service | None:
        with self._lock:
            svc = self._snapshot.services.get(service_id)
            if svc is None:
                return None
            if name is not None:
                for other in self._snapshot.services.values():
                    if other.id != service_id and other.name == name:
                        raise ValueError(f"Service with name {name!r} already exists")
                svc.name = name
            if description is not None:
                svc.description = description
            if enabled is not None:
                svc.enabled = enabled
            self._bump_version()
            return svc

    def delete_service(self, service_id: str) -> bool:
        with self._lock:
            if service_id not in self._snapshot.services:
                return False
            del self._snapshot.services[service_id]
            for rid in [
                r.id for r in self._snapshot.routes.values() if r.service_id == service_id
            ]:
                del self._snapshot.routes[rid]
            for uid in [
                u.id for u in self._snapshot.upstreams.values() if u.service_id == service_id
            ]:
                del self._snapshot.upstreams[uid]
            self._bump_version()
            return True

    # --- Routes ---
    def create_route(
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
        with self._lock:
            if service_id not in self._snapshot.services:
                raise ValueError(f"Unknown service_id: {service_id!r}")
            norm_prefix = path_prefix.rstrip("/") or "/"
            normalized_methods = list(
                dict.fromkeys(m.strip().upper() for m in methods)
            )
            if {"ANY", "*"} & set(normalized_methods):
                normalized_methods = ["ANY"]

            upper_methods = set(normalized_methods)
            for existing in self._snapshot.routes.values():
                if not existing.enabled:
                    continue
                existing_prefix = existing.path_prefix.rstrip("/") or "/"
                if existing_prefix == norm_prefix:
                    existing_methods = {m.upper() for m in existing.methods}
                    overlap = upper_methods & existing_methods
                    if (
                        overlap
                        or {"ANY", "*"} & upper_methods
                        or {"ANY", "*"} & existing_methods
                    ):
                        methods_str = sorted(overlap or upper_methods)
                        raise ValueError(
                            f"Route conflict on {norm_prefix!r} for methods {methods_str}"
                        )
            route = Route(
                id=f"rte_{uuid.uuid4().hex[:10]}",
                service_id=service_id,
                path_prefix=norm_prefix,
                methods=normalized_methods,
                required_scope=required_scope,
                rate_limit_per_minute=rate_limit_per_minute,
                timeout_seconds=timeout_seconds,
                strip_prefix=strip_prefix,
                auth_required=auth_required,
                enabled=enabled,
            )
            self._snapshot.routes[route.id] = route
            self._bump_version()
            return route

    # --- Upstreams ---
    def create_upstream(
        self,
        service_id: str,
        url: str,
        weight: int = 1,
        health_path: str = "/health",
        enabled: bool = True,
    ) -> Upstream:
        validated_url = validate_upstream_url(url, self._allowed_hosts)
        with self._lock:
            if service_id not in self._snapshot.services:
                raise ValueError(f"Unknown service_id: {service_id!r}")
            upstream = Upstream(
                id=f"ups_{uuid.uuid4().hex[:10]}",
                service_id=service_id,
                url=validated_url,
                weight=weight,
                health_path=health_path,
                healthy=True,
                enabled=enabled,
            )
            self._snapshot.upstreams[upstream.id] = upstream
            self._bump_version()
            return upstream

    def set_upstream_health(self, upstream_id: str, healthy: bool) -> bool:
        with self._lock:
            ups = self._snapshot.upstreams.get(upstream_id)
            if ups is None or ups.healthy == healthy:
                return False
            ups.healthy = healthy
            return True

    def get_healthy_upstreams(self, service_id: str) -> list[Upstream]:
        with self._lock:
            return [
                u
                for u in self._snapshot.upstreams.values()
                if u.service_id == service_id and u.enabled and u.healthy
            ]

    # --- API Keys ---
    def create_api_key(
        self,
        name: str,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        raw_key = generate_api_key()
        key_hash = hash_api_key(raw_key, self._key_pepper)
        record = ApiKeyRecord(
            id=f"key_{uuid.uuid4().hex[:10]}",
            name=name,
            key_hash=key_hash,
            scopes=list(scopes or []),
            expires_at=expires_at,
        )
        with self._lock:
            self._snapshot.api_keys[record.id] = record
            self._key_cache.pop(key_hash, None)
            self._bump_version()
        return record, raw_key

    def revoke_api_key(self, key_id: str) -> bool:
        with self._lock:
            record = self._snapshot.api_keys.get(key_id)
            if record is None:
                return False
            record.revoked = True
            self._key_cache.pop(record.key_hash, None)
            self._bump_version()
            return True

    def authenticate_key(self, raw_key: str) -> ApiKeyRecord | None:
        key_hash = hash_api_key(raw_key, self._key_pepper)
        now_mono = time.monotonic()

        with self._lock:
            cached = self._key_cache.get(key_hash)
            if cached is not None and cached[1] > now_mono:
                record = cached[0]
            else:
                record = next(
                    (k for k in self._snapshot.api_keys.values() if k.key_hash == key_hash),
                    None,
                )
                self._key_cache[key_hash] = (record, now_mono + self._key_cache_ttl)

        if record is None or record.revoked:
            return None
        if record.expires_at is not None:
            exp = record.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc):
                return None
        return record

