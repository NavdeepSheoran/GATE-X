"""Tests for health probes and runtime configuration consistency."""

import asyncio
from copy import deepcopy

import httpx
import pytest

from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.admin.store import ConfigStore
from gatex.models.domain import ConfigSnapshot, Service, Upstream
from gatex.resilience.health_checker import HealthChecker

PEPPER = "health-checker-test-pepper"


@pytest.fixture
def configuration():
    service = Service(
        id="svc_test",
        name="health-test-service",
    )

    upstream = Upstream(
        id="ups_test",
        service_id=service.id,
        url="http://localhost:8080",
        health_path="/health",
    )

    return ConfigSnapshot(
        version=1,
        services={service.id: service},
        upstreams={upstream.id: upstream},
    )


@pytest.fixture
def store(configuration):
    runtime = RuntimeConfigurationStore(PEPPER)
    runtime.publish_snapshot(configuration)
    return runtime


@pytest.fixture
def memory_store():
    return ConfigStore(
        key_pepper=PEPPER,
        allowed_hosts={"localhost", "127.0.0.1"},
        key_cache_ttl_seconds=5,
    )


def is_healthy(store):
    return store.snapshot().upstreams["ups_test"].healthy


# --- HTTP response handling ---


@pytest.mark.parametrize(
    "status_code",
    [200, 201, 204, 301, 302, 399],
)
async def test_successful_probe(store, status_code):
    def handler(request):
        return httpx.Response(status_code)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert is_healthy(store)


@pytest.mark.parametrize(
    "status_code",
    [400, 401, 403, 404, 429, 500, 502, 503],
)
async def test_failed_probe(store, status_code):
    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    def handler(request):
        return httpx.Response(status_code)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert not is_healthy(store)


@pytest.mark.parametrize(
    "error_type",
    [
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
        httpx.ReadError,
        httpx.RemoteProtocolError,
    ],
)
async def test_network_failure(store, error_type):
    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    def handler(request):
        raise error_type(
            "Simulated network failure",
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert not is_healthy(store)


async def test_correct_probe_url(store):
    requested_urls = []

    def handler(request):
        requested_urls.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert requested_urls == [
        "http://localhost:8080/health"
    ]


async def test_probe_uses_get_method(store):
    methods = []

    def handler(request):
        methods.append(request.method)
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert methods == ["GET"]


async def test_probe_timeout_configuration(store):
    timeouts = []

    def handler(request):
        timeouts.append(
            request.extensions["timeout"]
        )
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(
            store,
            client,
            timeout_seconds=1.5,
        )
        await checker.probe_once()

    assert timeouts[0]["connect"] == 1.5
    assert timeouts[0]["read"] == 1.5


# --- Empty and unavailable configuration ---


async def test_empty_configuration():
    store = RuntimeConfigurationStore(PEPPER)
    store.publish_snapshot(ConfigSnapshot(version=1))

    def handler(request):
        pytest.fail("Unexpected HTTP request")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()


async def test_unavailable_configuration(store):
    store.mark_unavailable()

    def handler(request):
        pytest.fail("Unavailable configuration was probed")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()


async def test_uninitialized_configuration():
    store = RuntimeConfigurationStore(PEPPER)

    def handler(request):
        pytest.fail("Uninitialized configuration was probed")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()


async def test_disabled_upstream(store, configuration):
    configuration.version = 2
    configuration.upstreams["ups_test"].enabled = False

    store.publish_snapshot(configuration)

    def handler(request):
        pytest.fail("Disabled upstream was probed")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert not is_healthy(store)


async def test_recovery_after_unavailability(
    store,
    configuration,
):
    requested_urls = []

    def handler(request):
        requested_urls.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)

        store.mark_unavailable()
        await checker.probe_once()

        assert requested_urls == []

        store.publish_snapshot(configuration)
        await checker.probe_once()

    assert len(requested_urls) == 1
    assert is_healthy(store)


# --- Stale health probe protection ---


@pytest.mark.parametrize(
    "change",
    [
        "url",
        "health_path",
        "disabled",
        "deleted",
        "unavailable",
        "new_generation",
    ],
)
async def test_stale_probe_result_rejected(
    store,
    configuration,
    change,
):
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        started.set()
        await release.wait()
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        task = asyncio.create_task(checker.probe_once())

        try:
            await asyncio.wait_for(
                started.wait(),
                timeout=5,
            )

            candidate = deepcopy(configuration)
            candidate.version = 2

            if change == "url":
                candidate.upstreams["ups_test"].url = (
                    "http://localhost:9090"
                )

            elif change == "health_path":
                candidate.upstreams["ups_test"].health_path = (
                    "/ready"
                )

            elif change == "disabled":
                candidate.upstreams["ups_test"].enabled = False

            elif change == "deleted":
                candidate.upstreams.clear()

            if change == "unavailable":
                store.mark_unavailable()
            else:
                store.publish_snapshot(candidate)

        finally:
            release.set()
            await asyncio.wait_for(task, timeout=5)

    if change == "unavailable":
        assert not store.is_available

    elif change == "deleted":
        assert store.snapshot().upstreams == {}

    else:
        assert not is_healthy(store)


async def test_fresh_probe_after_endpoint_change(
    store,
    configuration,
):
    configuration.version = 2
    configuration.upstreams["ups_test"].url = (
        "http://localhost:9090"
    )

    store.publish_snapshot(configuration)

    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    assert urls == [
        "http://localhost:9090/health"
    ]
    assert is_healthy(store)


async def test_missing_generation_rejected(store):
    def handler(request):
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)

        await checker._probe_upstream(
            "ups_test",
            "http://localhost:8080",
            "/health",
        )

    assert not is_healthy(store)


# --- Multiple upstreams ---


async def test_multiple_upstream_results(
    store,
    configuration,
):
    configuration.version = 2

    configuration.upstreams["ups_second"] = Upstream(
        id="ups_second",
        service_id="svc_test",
        url="http://localhost:9090",
    )

    store.publish_snapshot(configuration)

    def handler(request):
        if request.url.port == 8080:
            return httpx.Response(200)

        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        await checker.probe_once()

    snapshot = store.snapshot()

    assert snapshot.upstreams["ups_test"].healthy
    assert not snapshot.upstreams["ups_second"].healthy


async def test_multiple_probes_run_concurrently(
    store,
    configuration,
):
    configuration.version = 2

    configuration.upstreams["ups_second"] = Upstream(
        id="ups_second",
        service_id="svc_test",
        url="http://localhost:9090",
    )

    store.publish_snapshot(configuration)

    both_started = asyncio.Event()
    release = asyncio.Event()
    started_ports = set()

    async def handler(request):
        started_ports.add(request.url.port)

        if len(started_ports) == 2:
            both_started.set()

        await release.wait()
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        task = asyncio.create_task(checker.probe_once())

        try:
            await asyncio.wait_for(
                both_started.wait(),
                timeout=5,
            )
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=5)

    assert started_ports == {8080, 9090}

    assert all(
        upstream.healthy
        for upstream in store.snapshot().upstreams.values()
    )


# --- In-memory backward compatibility ---


async def test_memory_store_success(memory_store):
    service = memory_store.create_service("test-service")

    upstream = memory_store.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    memory_store.set_upstream_health(
        upstream.id,
        False,
    )

    def handler(request):
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(memory_store, client)
        await checker.probe_once()

    assert memory_store.snapshot().upstreams[
        upstream.id
    ].healthy


async def test_memory_store_failure(memory_store):
    service = memory_store.create_service("test-service")

    upstream = memory_store.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    def handler(request):
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(memory_store, client)
        await checker.probe_once()

    assert not memory_store.snapshot().upstreams[
        upstream.id
    ].healthy


# --- Background task lifecycle ---


async def test_stop_before_start(store):
    async with httpx.AsyncClient() as client:
        checker = HealthChecker(store, client)
        await checker.stop()

    assert checker._task is None


async def test_start_and_stop(store):
    probed = asyncio.Event()

    def handler(request):
        probed.set()
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        checker.start()

        task = checker._task

        try:
            await asyncio.wait_for(
                probed.wait(),
                timeout=5,
            )

            assert task is not None
            assert not task.done()

        finally:
            await checker.stop()

    assert checker._task is None
    assert task.done()


async def test_repeated_start_is_idempotent(store):
    async with httpx.AsyncClient() as client:
        checker = HealthChecker(store, client)

        checker.start()
        task = checker._task

        try:
            checker.start()
            assert checker._task is task
        finally:
            await checker.stop()


async def test_repeated_stop_is_safe(store):
    async with httpx.AsyncClient() as client:
        checker = HealthChecker(store, client)

        checker.start()
        await checker.stop()
        await checker.stop()

    assert checker._task is None


async def test_restart_after_stop(store):
    async with httpx.AsyncClient() as client:
        checker = HealthChecker(store, client)

        checker.start()
        first_task = checker._task

        await checker.stop()

        checker.start()

        try:
            assert checker._task is not first_task
            assert not checker._task.done()
        finally:
            await checker.stop()


async def test_periodic_probes(store):
    completed = asyncio.Event()
    probe_count = 0

    def handler(request):
        nonlocal probe_count

        probe_count += 1

        if probe_count >= 3:
            completed.set()

        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(
            store,
            client,
            interval_seconds=0.01,
        )

        checker.start()

        try:
            await asyncio.wait_for(
                completed.wait(),
                timeout=5,
            )
        finally:
            await checker.stop()

    assert probe_count >= 3


async def test_background_recovers_configuration(
    store,
    configuration,
):
    store.mark_unavailable()

    attempted = asyncio.Event()
    recovered = asyncio.Event()

    def handler(request):
        recovered.set()
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(
            store,
            client,
            interval_seconds=0.01,
        )

        original_probe = checker.probe_once

        async def observed_probe():
            await original_probe()
            attempted.set()

        checker.probe_once = observed_probe

        checker.start()

        try:
            await asyncio.wait_for(
                attempted.wait(),
                timeout=5,
            )

            assert not recovered.is_set()

            store.publish_snapshot(configuration)

            await asyncio.wait_for(
                recovered.wait(),
                timeout=5,
            )

        finally:
            await checker.stop()

    assert is_healthy(store)


async def test_cancel_active_probe(store):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(request):
        started.set()

        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
    ) as client:
        checker = HealthChecker(store, client)
        checker.start()

        try:
            await asyncio.wait_for(
                started.wait(),
                timeout=5,
            )
        finally:
            await checker.stop()

    assert cancelled.is_set()
    assert checker._task is None
    assert not is_healthy(store)