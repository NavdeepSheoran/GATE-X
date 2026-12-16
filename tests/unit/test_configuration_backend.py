"""Unit tests for the asynchronous in-memory configuration backend."""

from datetime import datetime, timedelta, timezone

import pytest

from gatex.admin.backend import (
    ConfigurationBackend,
    InMemoryConfigurationBackend,
)
from gatex.admin.store import ConfigStore
from gatex.core.security import hash_api_key

TEST_PEPPER = "backend-unit-test-pepper"


@pytest.fixture
def store() -> ConfigStore:
    return ConfigStore(
        key_pepper=TEST_PEPPER,
        allowed_hosts={"localhost", "127.0.0.1", "demo-upstream"},
        key_cache_ttl_seconds=5,
    )


@pytest.fixture
def backend(store: ConfigStore) -> ConfigurationBackend:
    return InMemoryConfigurationBackend(store)


async def test_initial_configuration(backend, store):
    assert await backend.list_services() == []
    assert store.snapshot().version == 1


async def test_create_service(backend, store):
    service = await backend.create_service(
        name="payment-service",
        description="Payment processing",
    )

    assert service.id.startswith("svc_")
    assert service.name == "payment-service"
    assert service.description == "Payment processing"
    assert service.enabled is True
    assert store.get_service(service.id) == service
    assert store.snapshot().version == 2


async def test_create_disabled_service(backend):
    service = await backend.create_service(
        name="disabled-service",
        enabled=False,
    )

    assert service.enabled is False


async def test_list_services(backend):
    first = await backend.create_service("first-service")
    second = await backend.create_service("second-service")

    services = await backend.list_services()

    assert {service.id for service in services} == {
        first.id,
        second.id,
    }


async def test_duplicate_service(backend, store):
    await backend.create_service("payment-service")
    version = store.snapshot().version

    with pytest.raises(ValueError):
        await backend.create_service("payment-service")

    assert store.snapshot().version == version


async def test_update_service(backend, store):
    service = await backend.create_service("old-name")

    updated = await backend.update_service(
        service.id,
        name="new-name",
        description="Updated description",
        enabled=False,
    )

    assert updated is not None
    assert updated.id == service.id
    assert updated.name == "new-name"
    assert updated.description == "Updated description"
    assert updated.enabled is False
    assert store.snapshot().version == 3


async def test_partial_service_update(backend):
    service = await backend.create_service(
        name="payment-service",
        description="Original description",
    )

    updated = await backend.update_service(
        service.id,
        enabled=False,
    )

    assert updated is not None
    assert updated.name == "payment-service"
    assert updated.description == "Original description"
    assert updated.enabled is False


async def test_update_missing_service(backend, store):
    assert await backend.update_service("svc_missing") is None
    assert store.snapshot().version == 1


async def test_update_duplicate_service_name(backend, store):
    first = await backend.create_service("first-service")
    second = await backend.create_service("second-service")
    version = store.snapshot().version

    with pytest.raises(ValueError):
        await backend.update_service(
            second.id,
            name=first.name,
        )

    assert store.snapshot().version == version


async def test_delete_service(backend, store):
    service = await backend.create_service("payment-service")

    assert await backend.delete_service(service.id) is True
    assert store.get_service(service.id) is None
    assert await backend.list_services() == []
    assert store.snapshot().version == 3


async def test_delete_missing_service(backend, store):
    assert await backend.delete_service("svc_missing") is False
    assert store.snapshot().version == 1


async def test_create_route(backend, store):
    service = await backend.create_service("payment-service")

    route = await backend.create_route(
        service_id=service.id,
        path_prefix="/api/payments/",
        methods=["get", "post"],
        required_scope="payments:read",
        rate_limit_per_minute=120,
        timeout_seconds=3.5,
        strip_prefix=True,
        auth_required=True,
        enabled=True,
    )

    assert route.id.startswith("rte_")
    assert route.service_id == service.id
    assert route.path_prefix == "/api/payments"
    assert route.methods == ["GET", "POST"]
    assert route.required_scope == "payments:read"
    assert route.rate_limit_per_minute == 120
    assert route.timeout_seconds == 3.5
    assert route.strip_prefix is True
    assert route.auth_required is True
    assert route.enabled is True
    assert store.snapshot().routes[route.id] == route


async def test_route_defaults(backend):
    service = await backend.create_service("payment-service")

    route = await backend.create_route(
        service_id=service.id,
        path_prefix="/api/payments",
        methods=["GET"],
    )

    assert route.required_scope is None
    assert route.rate_limit_per_minute == 100
    assert route.timeout_seconds == 5.0
    assert route.strip_prefix is False
    assert route.auth_required is True
    assert route.enabled is True


async def test_route_missing_service(backend, store):
    with pytest.raises(ValueError):
        await backend.create_route(
            service_id="svc_missing",
            path_prefix="/api/payments",
            methods=["GET"],
        )

    assert store.snapshot().version == 1


async def test_route_conflict(backend, store):
    service = await backend.create_service("payment-service")

    await backend.create_route(
        service.id,
        "/api/payments",
        ["GET"],
    )

    version = store.snapshot().version

    with pytest.raises(ValueError):
        await backend.create_route(
            service.id,
            "/api/payments/",
            ["get"],
        )

    assert store.snapshot().version == version


async def test_create_upstream(backend, store):
    service = await backend.create_service("payment-service")

    upstream = await backend.create_upstream(
        service_id=service.id,
        url="http://localhost:8080/",
        weight=5,
        health_path="/ready",
        enabled=True,
    )

    assert upstream.id.startswith("ups_")
    assert upstream.service_id == service.id
    assert upstream.url == "http://localhost:8080"
    assert upstream.weight == 5
    assert upstream.health_path == "/ready"
    assert upstream.enabled is True
    assert upstream.healthy is True
    assert store.snapshot().upstreams[upstream.id] == upstream


async def test_upstream_defaults(backend):
    service = await backend.create_service("payment-service")

    upstream = await backend.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    assert upstream.weight == 1
    assert upstream.health_path == "/health"
    assert upstream.enabled is True


async def test_upstream_missing_service(backend, store):
    with pytest.raises(ValueError):
        await backend.create_upstream(
            "svc_missing",
            "http://localhost:8080",
        )

    assert store.snapshot().version == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://untrusted.example",
        "ftp://localhost",
        "http://user:password@localhost",
        "http://",
    ],
)
async def test_reject_invalid_upstream(backend, store, url):
    service = await backend.create_service("payment-service")
    version = store.snapshot().version

    with pytest.raises(ValueError):
        await backend.create_upstream(service.id, url)

    assert store.snapshot().version == version


async def test_service_delete_cascades(backend, store):
    service = await backend.create_service("payment-service")

    route = await backend.create_route(
        service.id,
        "/api/payments",
        ["GET"],
    )

    upstream = await backend.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    assert await backend.delete_service(service.id) is True

    snapshot = store.snapshot()

    assert service.id not in snapshot.services
    assert route.id not in snapshot.routes
    assert upstream.id not in snapshot.upstreams


async def test_create_api_key(backend, store):
    record, raw_key = await backend.create_api_key(
        name="payment-client",
        scopes=["payments:read"],
    )

    assert record.id.startswith("key_")
    assert raw_key.startswith("gx_live_")
    assert record.name == "payment-client"
    assert record.scopes == ["payments:read"]
    assert record.revoked is False
    assert record.key_hash != raw_key
    assert record.key_hash == hash_api_key(raw_key, TEST_PEPPER)
    assert store.authenticate_key(raw_key) == record


async def test_api_key_default_scopes(backend):
    record, _ = await backend.create_api_key("default-client")

    assert record.scopes == []
    assert record.expires_at is None


async def test_unique_api_keys(backend):
    first, first_raw = await backend.create_api_key("client")
    second, second_raw = await backend.create_api_key("client")

    assert first.id != second.id
    assert first_raw != second_raw
    assert first.key_hash != second.key_hash


async def test_api_key_expiration(backend, store):
    expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    record, raw_key = await backend.create_api_key(
        "expired-client",
        expires_at=expires_at,
    )

    assert record.expires_at == expires_at
    assert store.authenticate_key(raw_key) is None


async def test_future_api_key_expiration(backend, store):
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    record, raw_key = await backend.create_api_key(
        "active-client",
        expires_at=expires_at,
    )

    assert record.expires_at == expires_at
    assert store.authenticate_key(raw_key) == record


async def test_revoke_api_key(backend, store):
    record, raw_key = await backend.create_api_key("payment-client")

    assert store.authenticate_key(raw_key) is not None
    assert await backend.revoke_api_key(record.id) is True
    assert store.authenticate_key(raw_key) is None
    assert store.snapshot().api_keys[record.id].revoked is True


async def test_revoke_missing_api_key(backend, store):
    assert await backend.revoke_api_key("key_missing") is False
    assert store.snapshot().version == 1


async def test_invalid_api_key(backend, store):
    await backend.create_api_key("payment-client")

    assert store.authenticate_key("invalid-key") is None


async def test_shared_runtime_store(backend, store):
    service = await backend.create_service("payment-service")

    upstream = await backend.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    assert store.set_upstream_health(upstream.id, False) is True
    assert store.get_healthy_upstreams(service.id) == []

    assert store.set_upstream_health(upstream.id, True) is True
    assert len(store.get_healthy_upstreams(service.id)) == 1


async def test_configuration_version_progression(backend, store):
    assert store.snapshot().version == 1

    service = await backend.create_service("payment-service")
    assert store.snapshot().version == 2

    await backend.create_route(
        service.id,
        "/api/payments",
        ["GET"],
    )
    assert store.snapshot().version == 3

    await backend.create_upstream(
        service.id,
        "http://localhost:8080",
    )
    assert store.snapshot().version == 4

    record, _ = await backend.create_api_key("payment-client")
    assert store.snapshot().version == 5

    await backend.revoke_api_key(record.id)
    assert store.snapshot().version == 6

    await backend.delete_service(service.id)
    assert store.snapshot().version == 7