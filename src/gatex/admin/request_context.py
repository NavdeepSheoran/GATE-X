"""Request-level configuration capture and consistency validation."""

from dataclasses import dataclass

from gatex.admin.manager import ConfigurationUnavailableError
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.admin.store import ConfigStore
from gatex.core.exceptions import ServiceUnavailableError
from gatex.models.domain import (
    ApiKeyRecord,
    ConfigSnapshot,
    Upstream,
)

RuntimeStore = ConfigStore | RuntimeConfigurationStore


@dataclass(frozen=True)
class RequestConfiguration:
    """Bind gateway request processing to a configuration generation."""

    store: RuntimeStore
    snapshot: ConfigSnapshot
    generation: int | None

    @classmethod
    def capture(
        cls,
        store: RuntimeStore,
    ) -> "RequestConfiguration":
        """Capture the configuration used by an incoming request."""

        try:
            if isinstance(store, RuntimeConfigurationStore):
                snapshot, generation = store.capture_snapshot()

                return cls(
                    store=store,
                    snapshot=snapshot,
                    generation=generation,
                )

            return cls(
                store=store,
                snapshot=store.snapshot(),
                generation=None,
            )

        except ConfigurationUnavailableError as exc:
            raise ServiceUnavailableError(
                "Gateway configuration is temporarily unavailable"
            ) from exc

    @property
    def version(self) -> int:
        """Return the captured configuration version."""

        return self.snapshot.version

    @property
    def is_persistent(self) -> bool:
        """Return whether generation validation is required."""

        return isinstance(
            self.store,
            RuntimeConfigurationStore,
        )

    def ensure_current(self) -> None:
        """Reject requests using an outdated runtime generation."""

        if not isinstance(
            self.store,
            RuntimeConfigurationStore,
        ):
            return

        if (
            self.generation is None
            or not self.store.is_current(self.generation)
        ):
            raise ServiceUnavailableError(
                "Gateway configuration changed during request processing"
            )

    def authenticate_key(
        self,
        raw_key: str,
    ) -> ApiKeyRecord | None:
        """Authenticate without accepting a changed generation."""

        self.ensure_current()

        try:
            record = self.store.authenticate_key(raw_key)

        except ConfigurationUnavailableError as exc:
            raise ServiceUnavailableError(
                "Gateway configuration is temporarily unavailable"
            ) from exc

        self.ensure_current()

        return record

    def get_healthy_upstreams(
        self,
        service_id: str,
    ) -> list[Upstream]:
        """Select healthy upstreams from the expected configuration."""

        self.ensure_current()

        try:
            upstreams = self.store.get_healthy_upstreams(
                service_id
            )

        except ConfigurationUnavailableError as exc:
            raise ServiceUnavailableError(
                "Gateway configuration is temporarily unavailable"
            ) from exc

        self.ensure_current()

        return upstreams