"""Gateway security and fail-closed integration tests."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from redis.exceptions import RedisError

from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.config import Settings
from gatex.core.security import hash_api_key
from gatex.main import create_app
from gatex.models.domain import (
    ApiKeyRecord,
    ConfigSnapshot,
    Route,
    Service,
    Upstream,
)

PEPPER = "proxy-security-test-pepper"
RAW_KEY = "gx_live_proxy_security_test_key"
ADMIN_TOKEN = "proxy-security-admin-token"

SERVICE_ID = "svc_security"
ROUTE_ID = "rte_security"
UPSTREAM_ID = "ups_security"
KEY_ID = "key_security"

PATH = "/api/security/items"


class ControlledRedis:
    """Redis test double with deterministic failure controls."""

    def __init__(self):
        self.counts = {}
        self.fail_mode = False
        self.pause = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.lock = asyncio.Lock()

    async def eval(self, script, numkeys, key, window):
        if self.pause:
            self.entered.set()
            await self.release.wait()

        if self.fail_mode:
            raise RedisError("Simulated Redis outage")

        async with self.lock:
            self.counts[key] = self.counts.get(key, 0) + 1
            return [self.counts[key], int(window)]

    async def aclose(self):
        return None


@pytest.fixture
async def environment():
    settings = Settings(
        database_enabled=False,
        admin_token=ADMIN_TOKEN,
        key_pepper=PEPPER,
        allowed_upstream_hosts="demo-upstream",
        max_request_body_bytes=1024,
        circuit_failure_threshold=3,
        circuit_cooldown_seconds=30.0,
    )

    redis = ControlledRedis()
    requests = []

    async def upstream_handler(request):
        requests.append(request)

        return httpx.Response(
            200,
            json={
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query.decode(),
                "body": request.content.decode(),
            },
        )

    service = Service(
        id=SERVICE_ID,
        name="security-service",
    )

    route = Route(
        id=ROUTE_ID,
        service_id=SERVICE_ID,
        path_prefix="/api/security",
        methods=["ANY"],
        required_scope="read",
        rate_limit_per_minute=100,
        auth_required=True,
    )

    upstream = Upstream(
        id=UPSTREAM_ID,
        service_id=SERVICE_ID,
        url="http://demo-upstream",
    )

    key = ApiKeyRecord(
        id=KEY_ID,
        name="security-client",
        key_hash=hash_api_key(RAW_KEY, PEPPER),
        scopes=["read"],
    )

    snapshot = ConfigSnapshot(
        version=1,
        services={SERVICE_ID: service},
        routes={ROUTE_ID: route},
        upstreams={UPSTREAM_ID: upstream},
        api_keys={KEY_ID: key},
    )

    runtime = RuntimeConfigurationStore(PEPPER)
    runtime.publish_snapshot(snapshot)

    runtime.set_upstream_health(
        UPSTREAM_ID,
        True,
        expected_generation=runtime.generation,
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(upstream_handler),
        follow_redirects=False,
    ) as upstream_client:
        app = create_app(
            settings=settings,
            redis_client=redis,
            http_client=upstream_client,
            enable_health_probes=False,
        )

        app.state.store = runtime

        transport = httpx.ASGITransport(
            app=app,
            client=("127.0.0.1", 12345),
        )

        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://gatex",
        ) as client:
            yield SimpleNamespace(
                client=client,
                app=app,
                runtime=runtime,
                snapshot=snapshot,
                redis=redis,
                requests=requests,
            )


def publish(environment):
    environment.snapshot.version += 1
    environment.runtime.publish_snapshot(
        environment.snapshot
    )


def valid_headers():
    return {"X-API-Key": RAW_KEY}


# --- Valid authentication ---


@pytest.mark.parametrize(
    "method",
    [
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "HEAD",
        "OPTIONS",
    ],
)
async def test_valid_authenticated_methods(environment, method):
    response = await environment.client.request(
        method,
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert environment.requests[0].method == method


@pytest.mark.parametrize(
    "scheme",
    ["Bearer", "bearer", "BEARER", "BeArEr"],
)
async def test_bearer_authentication(environment, scheme):
    response = await environment.client.get(
        PATH,
        headers={"Authorization": f"{scheme} {RAW_KEY}"},
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert "authorization" not in environment.requests[0].headers


# --- Invalid authentication ---


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-API-Key": ""},
        {"X-API-Key": "invalid"},
        {"X-API-Key": "gx_live_unknown"},
        {"X-API-Key": "gx_live_bad key"},
        {"X-API-Key": "gx_live_" + "a" * 257},
        {"Authorization": "Bearer invalid"},
        {"Authorization": "Basic dGVzdDp0ZXN0"},
        {"Authorization": "Bearer gx_live_unknown"},
        {"Authorization": "Bearer"},
        {"X-Admin-Token": ADMIN_TOKEN},
    ],
)
async def test_invalid_credentials_never_forward(
    environment,
    headers,
):
    response = await environment.client.get(
        PATH,
        headers=headers,
    )

    assert response.status_code == 401
    assert environment.requests == []


async def test_revoked_key_never_forwarded(environment):
    environment.snapshot.api_keys[KEY_ID].revoked = True
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 401
    assert environment.requests == []


@pytest.mark.parametrize("naive", [True, False])
async def test_expired_key_never_forwarded(environment, naive):
    expiration = datetime.now(timezone.utc) - timedelta(hours=1)

    if naive:
        expiration = expiration.replace(tzinfo=None)

    environment.snapshot.api_keys[KEY_ID].expires_at = expiration
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 401
    assert environment.requests == []


@pytest.mark.parametrize(
    "scopes",
    [
        [],
        ["write"],
        ["READ"],
        ["admin", "write"],
    ],
)
async def test_missing_scope_never_forwarded(environment, scopes):
    environment.snapshot.api_keys[KEY_ID].scopes = scopes
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 403
    assert environment.requests == []


# --- Gateway credential protection ---


@pytest.mark.parametrize(
    "header_name",
    ["X-API-Key", "x-api-key", "X-Api-Key"],
)
async def test_api_key_header_not_forwarded(
    environment,
    header_name,
):
    response = await environment.client.get(
        PATH,
        headers={header_name: RAW_KEY},
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert "x-api-key" not in environment.requests[0].headers


@pytest.mark.parametrize(
    "header_name",
    ["X-Admin-Token", "x-admin-token", "X-Admin-token"],
)
async def test_admin_token_not_forwarded(
    environment,
    header_name,
):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            header_name: ADMIN_TOKEN,
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert "x-admin-token" not in environment.requests[0].headers


@pytest.mark.parametrize(
    "authorization",
    [
        f"Bearer {RAW_KEY}",
        f"bearer {RAW_KEY}",
        "Bearer gx_live_another_gateway_key",
    ],
)
async def test_gateway_bearer_not_forwarded(
    environment,
    authorization,
):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "Authorization": authorization,
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert "authorization" not in environment.requests[0].headers


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer upstream-access-token",
        "Basic dGVzdDp0ZXN0",
        "Digest username=test",
    ],
)
async def test_independent_authorization_preserved(
    environment,
    authorization,
):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "Authorization": authorization,
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1

    assert (
        environment.requests[0].headers["authorization"]
        == authorization
    )


async def test_all_gateway_credentials_removed(environment):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "X-Admin-Token": ADMIN_TOKEN,
            "Authorization": f"Bearer {RAW_KEY}",
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1

    headers = environment.requests[0].headers

    assert "x-api-key" not in headers
    assert "x-admin-token" not in headers
    assert "authorization" not in headers


# --- Public route security ---


async def test_public_route_without_credentials(environment):
    environment.snapshot.routes[ROUTE_ID].auth_required = False
    publish(environment)

    response = await environment.client.get(PATH)

    assert response.status_code == 200
    assert len(environment.requests) == 1


async def test_public_route_strips_gateway_credentials(environment):
    environment.snapshot.routes[ROUTE_ID].auth_required = False
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "X-Admin-Token": ADMIN_TOKEN,
            "Authorization": f"Bearer {RAW_KEY}",
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1

    headers = environment.requests[0].headers

    assert "x-api-key" not in headers
    assert "x-admin-token" not in headers
    assert "authorization" not in headers


# --- Forwarding header protection ---


@pytest.mark.parametrize(
    "header_name",
    [
        "Forwarded",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-Port",
        "X-Real-IP",
    ],
)
async def test_forged_forwarding_headers_removed(
    environment,
    header_name,
):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            header_name: "forged-value",
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert header_name.lower() not in environment.requests[0].headers


async def test_forged_client_ip_replaced(environment):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "X-Forwarded-For": "203.0.113.100",
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1

    assert (
        environment.requests[0].headers["x-forwarded-for"]
        == "127.0.0.1"
    )


async def test_connection_nominated_header_removed(environment):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "Connection": "X-Internal-Secret",
            "X-Internal-Secret": "must-not-forward",
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1
    assert "x-internal-secret" not in environment.requests[0].headers


async def test_request_id_preserved(environment):
    response = await environment.client.get(
        PATH,
        headers={
            "X-API-Key": RAW_KEY,
            "X-Request-ID": "security-request-123",
        },
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1

    assert (
        environment.requests[0].headers["x-request-id"]
        == "security-request-123"
    )

    assert response.headers["x-request-id"] == "security-request-123"


# --- Request forwarding integrity ---


async def test_body_and_query_preserved(environment):
    response = await environment.client.post(
        PATH + "?page=2&limit=10",
        headers=valid_headers(),
        content=b'{"message":"security-test"}',
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1

    payload = response.json()

    assert payload["method"] == "POST"
    assert payload["path"] == PATH
    assert payload["query"] == "page=2&limit=10"
    assert payload["body"] == '{"message":"security-test"}'


async def test_oversized_body_never_forwarded(environment):
    response = await environment.client.post(
        PATH,
        headers=valid_headers(),
        content=b"x" * 1025,
    )

    assert response.status_code == 413
    assert environment.requests == []


async def test_body_at_limit_allowed(environment):
    response = await environment.client.post(
        PATH,
        headers=valid_headers(),
        content=b"x" * 1024,
    )

    assert response.status_code == 200
    assert len(environment.requests) == 1


# --- Configuration availability ---


async def test_uninitialized_runtime_fails_closed(environment):
    environment.app.state.store = RuntimeConfigurationStore(PEPPER)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


async def test_unavailable_runtime_fails_closed(environment):
    environment.runtime.mark_unavailable()

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


async def test_runtime_recovery(environment):
    environment.runtime.mark_unavailable()

    failed = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert failed.status_code == 503
    assert environment.requests == []

    publish(environment)

    recovered = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert recovered.status_code == 200
    assert len(environment.requests) == 1


# --- Routing and upstream availability ---


async def test_unmatched_route_never_forwarded(environment):
    response = await environment.client.get(
        "/api/unknown",
        headers=valid_headers(),
    )

    assert response.status_code == 404
    assert environment.requests == []


async def test_disabled_route_never_forwarded(environment):
    environment.snapshot.routes[ROUTE_ID].enabled = False
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 404
    assert environment.requests == []


async def test_disabled_service_never_forwarded(environment):
    environment.snapshot.services[SERVICE_ID].enabled = False
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 404
    assert environment.requests == []


async def test_disabled_upstream_never_forwarded(environment):
    environment.snapshot.upstreams[UPSTREAM_ID].enabled = False
    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


async def test_unhealthy_upstream_never_forwarded(environment):
    environment.runtime.set_upstream_health(
        UPSTREAM_ID,
        False,
        expected_generation=environment.runtime.generation,
    )

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


async def test_changed_endpoint_requires_health_probe(environment):
    environment.snapshot.upstreams[UPSTREAM_ID].url = (
        "http://demo-upstream:8081"
    )

    publish(environment)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


# --- Rate limiting and dependency failures ---


async def test_redis_outage_never_forwarded(environment):
    environment.redis.fail_mode = True

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


async def test_rate_limit_blocks_excess_requests(environment):
    environment.snapshot.routes[ROUTE_ID].rate_limit_per_minute = 5
    publish(environment)

    responses = await asyncio.gather(
        *[
            environment.client.get(
                PATH,
                headers=valid_headers(),
            )
            for _ in range(10)
        ]
    )

    statuses = [response.status_code for response in responses]

    assert statuses.count(200) == 5
    assert statuses.count(429) == 5
    assert len(environment.requests) == 5

    for response in responses:
        if response.status_code == 429:
            assert "retry-after" in response.headers


async def test_open_circuit_never_forwarded(environment):
    registry = environment.app.state.circuit_breakers

    for _ in range(3):
        registry.record_failure(UPSTREAM_ID)

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []


# --- Configuration changes during request processing ---


@pytest.mark.parametrize(
    "change",
    [
        "revoke_key",
        "remove_scope",
        "delete_route",
        "disable_route",
        "disable_service",
        "change_endpoint",
        "disable_upstream",
        "unavailable",
        "republish_same_version",
        "unrelated_update",
    ],
)
async def test_stale_request_never_forwarded(environment, change):
    environment.redis.pause = True

    task = asyncio.create_task(
        environment.client.get(
            PATH,
            headers=valid_headers(),
        )
    )

    try:
        await asyncio.wait_for(
            environment.redis.entered.wait(),
            timeout=5,
        )

        assert environment.requests == []

        if change == "revoke_key":
            environment.snapshot.api_keys[KEY_ID].revoked = True

        elif change == "remove_scope":
            environment.snapshot.api_keys[KEY_ID].scopes = []

        elif change == "delete_route":
            environment.snapshot.routes.clear()

        elif change == "disable_route":
            environment.snapshot.routes[ROUTE_ID].enabled = False

        elif change == "disable_service":
            environment.snapshot.services[SERVICE_ID].enabled = False

        elif change == "change_endpoint":
            environment.snapshot.upstreams[UPSTREAM_ID].url = (
                "http://demo-upstream:8081"
            )

        elif change == "disable_upstream":
            environment.snapshot.upstreams[UPSTREAM_ID].enabled = False

        elif change == "unrelated_update":
            environment.snapshot.services[SERVICE_ID].description = (
                "Updated description"
            )

        if change == "unavailable":
            environment.runtime.mark_unavailable()

        elif change == "republish_same_version":
            environment.runtime.publish_snapshot(
                environment.snapshot
            )

        else:
            publish(environment)

        environment.redis.release.set()

        response = await asyncio.wait_for(task, timeout=5)

        assert response.status_code == 503
        assert environment.requests == []

    finally:
        environment.redis.release.set()

        if not task.done():
            task.cancel()

        await asyncio.gather(task, return_exceptions=True)


async def test_revocation_rejects_subsequent_requests(environment):
    first = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert first.status_code == 200
    assert len(environment.requests) == 1

    environment.snapshot.api_keys[KEY_ID].revoked = True
    publish(environment)

    second = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert second.status_code == 401
    assert len(environment.requests) == 1


async def test_new_request_after_configuration_update(environment):
    first = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert first.status_code == 200

    environment.snapshot.services[SERVICE_ID].description = (
        "Updated service"
    )

    publish(environment)

    second = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert second.status_code == 200
    assert len(environment.requests) == 2


async def test_key_expiration_during_processing(
    environment,
    monkeypatch,
):
    from gatex.admin import runtime as runtime_module

    start = datetime.now(timezone.utc)

    class ControlledClock(datetime):
        current = start

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)

            return cls.current.astimezone(tz)

    monkeypatch.setattr(
        runtime_module,
        "datetime",
        ControlledClock,
    )

    environment.snapshot.api_keys[KEY_ID].expires_at = (
        start + timedelta(seconds=10)
    )

    publish(environment)

    environment.redis.pause = True

    task = asyncio.create_task(
        environment.client.get(
            PATH,
            headers=valid_headers(),
        )
    )

    try:
        await asyncio.wait_for(
            environment.redis.entered.wait(),
            timeout=5,
        )

        ControlledClock.current = start + timedelta(seconds=20)

        environment.redis.release.set()

        response = await asyncio.wait_for(task, timeout=5)

        assert response.status_code == 401
        assert environment.requests == []

    finally:
        environment.redis.release.set()

        if not task.done():
            task.cancel()

        await asyncio.gather(task, return_exceptions=True)


# --- Post-reservation configuration invalidation ---


@pytest.mark.parametrize("recovering", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "unavailable",
        "republish_same_version",
        "revoke_key",
        "remove_scope",
        "disable_route",
        "delete_route",
        "disable_service",
        "disable_upstream",
        "change_endpoint",
        "unrelated_update",
    ],
)
async def test_configuration_change_after_reservation(
    environment,
    monkeypatch,
    recovering,
    change,
):
    from gatex.resilience.circuit_breaker import CircuitState

    registry = environment.app.state.circuit_breakers

    clock = [100.0]

    monkeypatch.setattr(
        registry,
        "_clock",
        lambda: clock[0],
    )

    if recovering:
        for _ in range(3):
            registry.record_failure(UPSTREAM_ID)

        assert registry.get_state(UPSTREAM_ID) == CircuitState.OPEN

        clock[0] += 30.0

    original_reserve = registry.reserve_request
    reservations = []

    def reserve_and_invalidate(upstream_id):
        reservation = original_reserve(upstream_id)

        assert reservation is not None
        assert reservation.is_probe == recovering

        reservations.append(reservation)

        if change == "unavailable":
            environment.runtime.mark_unavailable()

        elif change == "republish_same_version":
            environment.runtime.publish_snapshot(
                environment.snapshot
            )

        else:
            if change == "revoke_key":
                environment.snapshot.api_keys[KEY_ID].revoked = True

            elif change == "remove_scope":
                environment.snapshot.api_keys[KEY_ID].scopes = []

            elif change == "disable_route":
                environment.snapshot.routes[ROUTE_ID].enabled = False

            elif change == "delete_route":
                environment.snapshot.routes.clear()

            elif change == "disable_service":
                environment.snapshot.services[SERVICE_ID].enabled = False

            elif change == "disable_upstream":
                environment.snapshot.upstreams[UPSTREAM_ID].enabled = False

            elif change == "change_endpoint":
                environment.snapshot.upstreams[UPSTREAM_ID].url = (
                    "http://demo-upstream:8081"
                )

            elif change == "unrelated_update":
                environment.snapshot.services[SERVICE_ID].description = (
                    "Configuration changed after reservation"
                )

            publish(environment)

        return reservation

    monkeypatch.setattr(
        registry,
        "reserve_request",
        reserve_and_invalidate,
    )

    response = await environment.client.get(
        PATH,
        headers=valid_headers(),
    )

    assert response.status_code == 503
    assert environment.requests == []
    assert len(reservations) == 1

    assert registry.release_reservation(
        reservations[0]
    ) is False

    circuit = registry._circuits[UPSTREAM_ID]

    assert not circuit.reservations
    assert circuit.half_open_in_flight == 0

    if recovering:
        assert registry.get_state(
            UPSTREAM_ID
        ) == CircuitState.HALF_OPEN

    else:
        assert registry.get_state(
            UPSTREAM_ID
        ) == CircuitState.CLOSED

        assert circuit.consecutive_failures == 0

    assert registry.can_attempt(UPSTREAM_ID)

    replacement = original_reserve(UPSTREAM_ID)

    assert replacement is not None
    assert replacement.is_probe == recovering
    assert registry.release_reservation(replacement)


@pytest.mark.parametrize("recovering", [False, True])
async def test_unexpected_pre_forward_error_releases_reservation(
    environment,
    monkeypatch,
    recovering,
):
    from gatex.admin.request_context import RequestConfiguration
    from gatex.resilience.circuit_breaker import CircuitState

    registry = environment.app.state.circuit_breakers
    clock = [100.0]

    monkeypatch.setattr(
        registry,
        "_clock",
        lambda: clock[0],
    )

    if recovering:
        for _ in range(3):
            registry.record_failure(UPSTREAM_ID)

        clock[0] += 30.0

    original_reserve = registry.reserve_request
    original_ensure = RequestConfiguration.ensure_current
    reservations = []

    def reserve(upstream_id):
        reservation = original_reserve(upstream_id)

        assert reservation is not None
        reservations.append(reservation)

        return reservation

    def ensure_current(configuration):
        if reservations:
            raise RuntimeError("Simulated pre-forward failure")

        return original_ensure(configuration)

    monkeypatch.setattr(
        registry,
        "reserve_request",
        reserve,
    )

    monkeypatch.setattr(
        RequestConfiguration,
        "ensure_current",
        ensure_current,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated pre-forward failure",
    ):
        await environment.client.get(
            PATH,
            headers=valid_headers(),
        )

    assert len(reservations) == 1
    assert environment.requests == []

    circuit = registry._circuits[UPSTREAM_ID]

    assert not circuit.reservations
    assert circuit.half_open_in_flight == 0

    expected_state = (
        CircuitState.HALF_OPEN
        if recovering
        else CircuitState.CLOSED
    )

    assert registry.get_state(
        UPSTREAM_ID
    ) == expected_state

    assert registry.can_attempt(UPSTREAM_ID)

    if not recovering:
        assert circuit.consecutive_failures == 0
