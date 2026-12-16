"""Periodic async health probes for registered upstreams."""

import asyncio
import contextlib

import httpx

from gatex.admin.manager import ConfigurationUnavailableError
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.admin.store import ConfigStore
from gatex.core.logging import get_logger

logger = get_logger("health_checker")


class HealthChecker:
    """Run periodic health probes against enabled upstreams."""

    def __init__(
        self,
        store: ConfigStore | RuntimeConfigurationStore,
        client: httpx.AsyncClient,
        interval_seconds: float = 10.0,
        timeout_seconds: float = 2.0,
    ) -> None:
        self._store = store
        self._client = client
        self._interval = interval_seconds
        self._timeout = timeout_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        """Start the background health checker."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop the background health checker safely."""
        self._stop_event.set()

        if self._task is not None:
            self._task.cancel()

            with contextlib.suppress(asyncio.CancelledError):
                await self._task

            self._task = None

    async def probe_once(self) -> None:
        """Probe upstreams from one consistent configuration snapshot."""
        generation: int | None = None

        try:
            if isinstance(self._store, RuntimeConfigurationStore):
                snapshot, generation = self._store.capture_snapshot()
            else:
                snapshot = self._store.snapshot()

        except ConfigurationUnavailableError:
            # Configuration may be temporarily unavailable during
            # persistent writes or database recovery.
            return

        upstreams = [
            upstream
            for upstream in snapshot.upstreams.values()
            if upstream.enabled
        ]

        if not upstreams:
            return

        await asyncio.gather(
            *(
                self._probe_upstream(
                    upstream.id,
                    upstream.url,
                    upstream.health_path,
                    generation,
                )
                for upstream in upstreams
            )
        )

    async def _probe_upstream(
        self,
        upstream_id: str,
        url: str,
        health_path: str,
        generation: int | None = None,
    ) -> None:
        """Probe an endpoint and safely publish its health result."""
        target = f"{url.rstrip('/')}/{health_path.lstrip('/')}"
        healthy = False

        try:
            response = await self._client.get(
                target,
                timeout=self._timeout,
            )

            healthy = 200 <= response.status_code < 400

        except httpx.HTTPError:
            healthy = False

        if isinstance(self._store, RuntimeConfigurationStore):
            if generation is None:
                return

            changed = self._store.set_upstream_health(
                upstream_id,
                healthy,
                expected_generation=generation,
            )

        else:
            changed = self._store.set_upstream_health(
                upstream_id,
                healthy,
            )

        if changed:
            logger.info(
                "Upstream health state changed",
                extra={
                    "extra_fields": {
                        "upstream_id": upstream_id,
                        "healthy": healthy,
                    }
                },
            )

    async def _run_loop(self) -> None:
        """Run health probes until shutdown is requested."""
        while not self._stop_event.is_set():
            await self.probe_once()

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._interval,
                )

            except asyncio.TimeoutError:
                continue