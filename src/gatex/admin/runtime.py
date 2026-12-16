"""Thread-safe runtime configuration and atomic snapshot publication."""

import threading
from copy import deepcopy
from datetime import datetime, timezone

from gatex.admin.manager import (
    ConfigurationPublicationError,
    ConfigurationUnavailableError,
)
from gatex.core.security import hash_api_key
from gatex.models.domain import ApiKeyRecord, ConfigSnapshot, Upstream


class RuntimeConfigurationStore:
    """Maintain an isolated runtime snapshot of persistent configuration."""

    def __init__(self, key_pepper: str) -> None:
        if not isinstance(key_pepper, str) or not key_pepper.strip():
            raise ValueError("API key pepper must not be empty")

        self._lock = threading.RLock()
        self._key_pepper = key_pepper
        self._snapshot = ConfigSnapshot(version=0)
        self._available = False
        self._generation = 0
        self._key_index: dict[str, ApiKeyRecord] = {}

    @property
    def is_available(self) -> bool:
        """Return whether runtime configuration can safely be used."""
        with self._lock:
            return self._available

    @property
    def version(self) -> int:
        """Return the last successfully published configuration version."""
        with self._lock:
            return self._snapshot.version

    @property
    def generation(self) -> int:
        """Return the local runtime publication generation."""
        with self._lock:
            return self._generation

    def _require_available(self) -> None:
        if not self._available:
            raise ConfigurationUnavailableError(
                "Runtime configuration is unavailable"
            )

    def mark_unavailable(self) -> None:
        """Prevent runtime requests from using stale configuration."""
        with self._lock:
            self._available = False
            self._generation += 1

    @staticmethod
    def _validate_snapshot(snapshot: ConfigSnapshot) -> None:
        """Validate configuration structure before publication."""
        if not isinstance(snapshot, ConfigSnapshot):
            raise ConfigurationPublicationError(
                "Invalid configuration snapshot"
            )

        if type(snapshot.version) is not int or snapshot.version < 1:
            raise ConfigurationPublicationError(
                "Invalid configuration snapshot version"
            )

        for service_id, service in snapshot.services.items():
            if service_id != service.id:
                raise ConfigurationPublicationError(
                    "Service identifier mismatch"
                )

        for route_id, route in snapshot.routes.items():
            if route_id != route.id:
                raise ConfigurationPublicationError(
                    "Route identifier mismatch"
                )

            if route.service_id not in snapshot.services:
                raise ConfigurationPublicationError(
                    "Route references an unknown service"
                )

        for upstream_id, upstream in snapshot.upstreams.items():
            if upstream_id != upstream.id:
                raise ConfigurationPublicationError(
                    "Upstream identifier mismatch"
                )

            if upstream.service_id not in snapshot.services:
                raise ConfigurationPublicationError(
                    "Upstream references an unknown service"
                )

        key_hashes: set[str] = set()

        for key_id, record in snapshot.api_keys.items():
            if key_id != record.id:
                raise ConfigurationPublicationError(
                    "API key identifier mismatch"
                )

            if not record.key_hash:
                raise ConfigurationPublicationError(
                    "API key hash must not be empty"
                )

            if record.key_hash in key_hashes:
                raise ConfigurationPublicationError(
                    "Duplicate API key hash"
                )

            key_hashes.add(record.key_hash)

    @staticmethod
    def _same_upstream_endpoint(
        previous: Upstream,
        current: Upstream,
    ) -> bool:
        """Check whether existing health information remains applicable."""
        return (
            previous.id == current.id
            and previous.service_id == current.service_id
            and previous.url == current.url
            and previous.health_path == current.health_path
            and previous.enabled == current.enabled
        )

    def publish_snapshot(self, snapshot: ConfigSnapshot) -> None:
        """Atomically publish an isolated configuration snapshot."""
        candidate = deepcopy(snapshot)
        self._validate_snapshot(candidate)

        key_index = {
            record.key_hash: record
            for record in candidate.api_keys.values()
        }

        with self._lock:
            if candidate.version < self._snapshot.version:
                raise ConfigurationPublicationError(
                    "Configuration version moved backwards"
                )

            for upstream_id, upstream in candidate.upstreams.items():
                previous = self._snapshot.upstreams.get(upstream_id)

                if previous is not None and self._same_upstream_endpoint(
                    previous,
                    upstream,
                ):
                    upstream.healthy = previous.healthy
                else:
                    # New or changed endpoints must pass a health probe.
                    upstream.healthy = False

            self._snapshot = candidate
            self._key_index = key_index
            self._generation += 1
            self._available = True

    def snapshot(self) -> ConfigSnapshot:
        """Return an independent copy of the current configuration."""
        with self._lock:
            self._require_available()
            return deepcopy(self._snapshot)

    def capture_snapshot(self) -> tuple[ConfigSnapshot, int]:
        """Capture configuration and its publication generation together."""
        with self._lock:
            self._require_available()

            return (
                deepcopy(self._snapshot),
                self._generation,
            )

    def is_current(self, generation: int) -> bool:
        """Check whether a captured configuration remains current."""
        with self._lock:
            return (
                self._available
                and generation == self._generation
            )

    def set_upstream_health(
        self,
        upstream_id: str,
        healthy: bool,
        *,
        expected_generation: int,
    ) -> bool:
        """Apply a health result only to its original configuration."""
        with self._lock:
            if not self._available:
                return False

            if expected_generation != self._generation:
                return False

            upstream = self._snapshot.upstreams.get(upstream_id)

            if upstream is None or not upstream.enabled:
                return False

            if upstream.healthy == healthy:
                return False

            upstream.healthy = healthy
            return True

    def get_healthy_upstreams(
        self,
        service_id: str,
    ) -> list[Upstream]:
        """Return isolated copies of healthy and enabled upstreams."""
        with self._lock:
            self._require_available()

            service = self._snapshot.services.get(service_id)

            if service is None or not service.enabled:
                return []

            return deepcopy(
                [
                    upstream
                    for upstream in self._snapshot.upstreams.values()
                    if upstream.service_id == service_id
                    and upstream.enabled
                    and upstream.healthy
                ]
            )

    def authenticate_key(
        self,
        raw_key: str,
    ) -> ApiKeyRecord | None:
        """Authenticate against the currently published API key index."""
        with self._lock:
            self._require_available()

            if not isinstance(raw_key, str) or not raw_key:
                return None

            if not raw_key.startswith("gx_live_"):
                return None

            if len(raw_key) > 256 or not raw_key.isascii():
                return None

            if any(
                char.isspace()
                or ord(char) < 32
                or ord(char) == 127
                for char in raw_key
            ):
                return None

            key_hash = hash_api_key(
                raw_key,
                self._key_pepper,
            )

            record = self._key_index.get(key_hash)

            if record is None or record.revoked:
                return None

            if record.expires_at is not None:
                expiration = record.expires_at

                if expiration.tzinfo is None:
                    expiration = expiration.replace(
                        tzinfo=timezone.utc
                    )

                if expiration <= datetime.now(timezone.utc):
                    return None

            return deepcopy(record)