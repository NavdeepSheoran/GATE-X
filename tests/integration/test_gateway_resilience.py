"""Gateway integration tests for circuit breaker resilience."""

import asyncio

import httpx
import pytest
import pytest_asyncio

from gatex.config import Settings
from gatex.main import create_app
from gatex.resilience.circuit_breaker import CircuitState


class FakeRedis:
    """Minimal Redis implementation for isolated gateway testing."""

    def __init__(self):
        self._counters = {}

    async def eval(self, script, numkeys, key, window):
        current = self._counters.get(key, 0) + 1
        self._counters[key] = current
        return [current, int(window)]

    async def ping(self):
        return True

    async def aclose(self):
        pass


class FakeClock:
    """Deterministic clock for circuit recovery."""

    def __init__(self):
        self.current = 100.0

    def __call__(self):
        return self.current

    def advance(self, seconds):
        self.current += seconds


class ControlledUpstream:
    """Controllable upstream HTTP transport."""

    def __init__(self):
        self.requests = []
        self.status = 200
        self.error = None
        self.block = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def handle(self, request):
        self.requests.append(request)

        if self.block:
            self.entered.set()
            await self.release.wait()

        if self.error is not None:
            raise self.error(
                "Simulated upstream failure",
                request=request,
            )

        return httpx.Response(
            self.status,
            json={"host": request.url.host},
        )


@pytest_asyncio.fixture
async def gateway():
    upstream = ControlledUpstream()
    clock = FakeClock()

    settings = Settings(
        admin_token="resilience-test-admin",
        key_pepper="resilience-test-pepper",
        allowed_upstream_hosts="upstream-a,upstream-b,upstream-c",
        circuit_failure_threshold=3,
        circuit_cooldown_seconds=10,
        database_enabled=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(upstream.handle),
    ) as upstream_client:
        app = create_app(
            settings=settings,
            redis_client=FakeRedis(),
            http_client=upstream_client,
            enable_health_probes=False,
        )

        store = app.state.store
        registry = app.state.circuit_breakers
        registry._clock = clock

        service = store.create_service(
            name="resilience-service",
        )

        store.create_route(
            service_id=service.id,
            path_prefix="/api/resilience",
            methods=["ANY"],
            auth_required=False,
            rate_limit_per_minute=10000,
        )

        upstreams = [
            store.create_upstream(
                service_id=service.id,
                url=f"http://{host}",
            )
            for host in (
                "upstream-a",
                "upstream-b",
                "upstream-c",
            )
        ]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway",
        ) as client:
            yield {
                "app": app,
                "client": client,
                "store": store,
                "registry": registry,
                "clock": clock,
                "upstream": upstream,
                "upstreams": upstreams,
            }


def open_circuit(registry, upstream_id):
    for _ in range(3):
        registry.record_failure(upstream_id)

    assert registry.get_state(upstream_id) == CircuitState.OPEN


def open_all(gateway):
    for upstream in gateway["upstreams"]:
        open_circuit(
            gateway["registry"],
            upstream.id,
        )


def active_reservations(registry):
    return sum(
        len(circuit.reservations)
        for circuit in registry._circuits.values()
    )


# --- Normal request completion ---


@pytest.mark.parametrize("status", [200, 201, 400, 404, 429])
async def test_normal_completion_releases_reservation(
    gateway,
    status,
):
    gateway["upstream"].status = status

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == status
    assert active_reservations(gateway["registry"]) == 0


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_failure_completion_releases_reservation(
    gateway,
    status,
):
    gateway["upstream"].status = status

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == status
    assert active_reservations(gateway["registry"]) == 0


@pytest.mark.parametrize("count", [10, 50, 100])
async def test_repeated_requests_do_not_leak_reservations(
    gateway,
    count,
):
    for _ in range(count):
        response = await gateway["client"].get(
            "/api/resilience",
        )

        assert response.status_code == 200

    assert len(gateway["upstream"].requests) == count
    assert active_reservations(gateway["registry"]) == 0


# --- Open circuit behavior ---


async def test_all_open_circuits_return_503(gateway):
    open_all(gateway)

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == 503
    assert not gateway["upstream"].requests
    assert active_reservations(gateway["registry"]) == 0


@pytest.mark.parametrize("index", [0, 1, 2])
async def test_open_upstream_is_skipped(gateway, index):
    blocked = gateway["upstreams"][index]

    open_circuit(
        gateway["registry"],
        blocked.id,
    )

    blocked_host = httpx.URL(blocked.url).host

    for _ in range(12):
        response = await gateway["client"].get(
            "/api/resilience",
        )

        assert response.status_code == 200
        assert response.json()["host"] != blocked_host

    assert active_reservations(gateway["registry"]) == 0


# --- Recovery probe allocation ---


async def test_only_selected_upstream_reserves_probe(gateway):
    open_all(gateway)
    gateway["clock"].advance(10)

    upstream = gateway["upstream"]
    registry = gateway["registry"]

    upstream.block = True

    task = asyncio.create_task(
        gateway["client"].get("/api/resilience")
    )

    try:
        await asyncio.wait_for(
            upstream.entered.wait(),
            timeout=5,
        )

        assert active_reservations(registry) == 1

        available = [
            item
            for item in gateway["upstreams"]
            if registry.can_attempt(item.id)
        ]

        assert len(available) == 2

    finally:
        upstream.release.set()
        await asyncio.gather(
            task,
            return_exceptions=True,
        )

    assert task.result().status_code == 200
    assert active_reservations(registry) == 0


async def test_three_recovering_upstreams_can_receive_probes(
    gateway,
):
    open_all(gateway)
    gateway["clock"].advance(10)

    upstream = gateway["upstream"]
    upstream.block = True

    tasks = [
        asyncio.create_task(
            gateway["client"].get("/api/resilience")
        )
        for _ in range(3)
    ]

    async def wait_for_requests():
        while len(upstream.requests) < 3:
            await asyncio.sleep(0.001)

    try:
        await asyncio.wait_for(
            wait_for_requests(),
            timeout=5,
        )

        assert active_reservations(gateway["registry"]) == 3

        hosts = {
            request.url.host
            for request in upstream.requests
        }

        assert len(hosts) == 3

        blocked = await gateway["client"].get(
            "/api/resilience",
        )

        assert blocked.status_code == 503

    finally:
        upstream.release.set()
        await asyncio.gather(
            *tasks,
            return_exceptions=True,
        )

    assert all(
        task.result().status_code == 200
        for task in tasks
    )

    assert active_reservations(gateway["registry"]) == 0


# --- Reservation fallback ---


@pytest.mark.parametrize("denied_count", [1, 2])
async def test_reservation_denial_uses_alternative(
    gateway,
    monkeypatch,
    denied_count,
):
    registry = gateway["registry"]
    original = registry.reserve_request
    denied = []

    def reserve(upstream_id):
        if len(denied) < denied_count:
            denied.append(upstream_id)
            return None

        return original(upstream_id)

    monkeypatch.setattr(
        registry,
        "reserve_request",
        reserve,
    )

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == 200
    assert len(denied) == denied_count
    assert len(set(denied)) == denied_count
    assert len(gateway["upstream"].requests) == 1

    denied_hosts = {
        httpx.URL(item.url).host
        for item in gateway["upstreams"]
        if item.id in denied
    }

    assert response.json()["host"] not in denied_hosts
    assert active_reservations(registry) == 0


async def test_all_reservations_denied_returns_503(
    gateway,
    monkeypatch,
):
    registry = gateway["registry"]
    attempts = []

    def deny(upstream_id):
        attempts.append(upstream_id)
        return None

    monkeypatch.setattr(
        registry,
        "reserve_request",
        deny,
    )

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == 503
    assert len(attempts) == 3
    assert len(set(attempts)) == 3
    assert not gateway["upstream"].requests
    assert active_reservations(registry) == 0


# --- Cancellation cleanup ---


@pytest.mark.parametrize("recovering", [False, True])
async def test_cancelled_request_releases_reservation(
    gateway,
    recovering,
):
    registry = gateway["registry"]
    upstream = gateway["upstream"]

    if recovering:
        open_all(gateway)
        gateway["clock"].advance(10)

    upstream.block = True

    task = asyncio.create_task(
        gateway["client"].get("/api/resilience")
    )

    try:
        await asyncio.wait_for(
            upstream.entered.wait(),
            timeout=5,
        )

        assert active_reservations(registry) == 1

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert active_reservations(registry) == 0

        if recovering:
            assert all(
                registry.can_attempt(item.id)
                for item in gateway["upstreams"]
            )

    finally:
        upstream.release.set()

        if not task.done():
            task.cancel()

        await asyncio.gather(
            task,
            return_exceptions=True,
        )

    upstream.block = False

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == 200
    assert active_reservations(registry) == 0


# --- Transport failures ---


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (httpx.ConnectError, 502),
        (httpx.ReadError, 502),
        (httpx.ConnectTimeout, 504),
        (httpx.ReadTimeout, 504),
    ],
)
async def test_transport_failure_cleans_reservation(
    gateway,
    error,
    expected_status,
):
    gateway["upstream"].error = error

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == expected_status
    assert active_reservations(gateway["registry"]) == 0


# --- Recovery outcomes ---


@pytest.mark.parametrize("status", [200, 201, 204])
async def test_successful_recovery_closes_selected_circuit(
    gateway,
    status,
):
    open_all(gateway)
    gateway["clock"].advance(10)
    gateway["upstream"].status = status

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == status

    host = gateway["upstream"].requests[-1].url.host

    selected = next(
        item
        for item in gateway["upstreams"]
        if httpx.URL(item.url).host == host
    )

    assert (
        gateway["registry"].get_state(selected.id)
        == CircuitState.CLOSED
    )

    assert active_reservations(gateway["registry"]) == 0


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_failed_recovery_reopens_selected_circuit(
    gateway,
    status,
):
    open_all(gateway)
    gateway["clock"].advance(10)
    gateway["upstream"].status = status

    response = await gateway["client"].get(
        "/api/resilience",
    )

    assert response.status_code == status

    host = gateway["upstream"].requests[-1].url.host

    selected = next(
        item
        for item in gateway["upstreams"]
        if httpx.URL(item.url).host == host
    )

    assert (
        gateway["registry"].get_state(selected.id)
        == CircuitState.OPEN
    )

    assert gateway["registry"].can_attempt(selected.id) is False
    assert active_reservations(gateway["registry"]) == 0


# --- Stale response isolation ---


@pytest.mark.parametrize("late_status", [200, 500])
async def test_late_response_cannot_change_new_generation(
    gateway,
    late_status,
):
    upstream = gateway["upstream"]
    registry = gateway["registry"]

    upstream.block = True
    upstream.status = late_status

    task = asyncio.create_task(
        gateway["client"].get("/api/resilience")
    )

    try:
        await asyncio.wait_for(
            upstream.entered.wait(),
            timeout=5,
        )

        host = upstream.requests[-1].url.host

        selected = next(
            item
            for item in gateway["upstreams"]
            if httpx.URL(item.url).host == host
        )

        open_circuit(registry, selected.id)
        gateway["clock"].advance(10)

        recovery = registry.reserve_request(selected.id)

        assert recovery is not None
        assert recovery.is_probe is True

        upstream.release.set()

        response = await asyncio.wait_for(
            task,
            timeout=5,
        )

        assert response.status_code == late_status

        assert (
            registry.get_state(selected.id)
            == CircuitState.HALF_OPEN
        )

        assert registry.reserve_request(selected.id) is None
        assert registry.complete_success(recovery) is True

        assert (
            registry.get_state(selected.id)
            == CircuitState.CLOSED
        )

    finally:
        upstream.release.set()

        if not task.done():
            task.cancel()

        await asyncio.gather(
            task,
            return_exceptions=True,
        )

    assert active_reservations(registry) == 0
