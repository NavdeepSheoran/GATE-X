"""Regression tests for administrative backend and store consistency."""

import httpx
import pytest

from gatex.admin.backend import InMemoryConfigurationBackend
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.admin.store import ConfigStore
from gatex.config import Settings
from gatex.main import create_app
from gatex.models.domain import ConfigSnapshot

ADMIN_TOKEN = "backend-binding-test-admin"
KEY_PEPPER = "backend-binding-test-pepper"

HEADERS = {"X-Admin-Token": ADMIN_TOKEN}

OPERATIONS = [
    ("POST", "/admin/services", {"name": "blocked-service"}),
    ("GET", "/admin/services", None),
    ("PATCH", "/admin/services/missing", {"enabled": False}),
    ("DELETE", "/admin/services/missing", None),
    (
        "POST",
        "/admin/routes",
        {
            "service_id": "missing",
            "path_prefix": "/api/binding",
        },
    ),
    (
        "POST",
        "/admin/upstreams",
        {
            "service_id": "missing",
            "url": "http://localhost:8080",
        },
    ),
    ("POST", "/admin/api-keys", {"name": "blocked-key"}),
    ("DELETE", "/admin/api-keys/missing", None),
]


def make_store():
    return ConfigStore(
        key_pepper=KEY_PEPPER,
        allowed_hosts={"localhost", "127.0.0.1"},
        key_cache_ttl_seconds=5,
    )


def make_app(database_enabled=False):
    return create_app(
        settings=Settings(
            database_enabled=database_enabled,
            admin_token=ADMIN_TOKEN,
            key_pepper=KEY_PEPPER,
            allowed_upstream_hosts="localhost,127.0.0.1",
        ),
        enable_health_probes=False,
    )


def test_memory_backend_binding_identity():
    original = make_store()
    other = make_store()

    backend = InMemoryConfigurationBackend(original)

    assert backend.is_bound_to(original)
    assert not backend.is_bound_to(other)
    assert not backend.is_bound_to(None)
    assert not backend.is_bound_to(RuntimeConfigurationStore(KEY_PEPPER))


@pytest.mark.parametrize("method,path,payload", OPERATIONS)
@pytest.mark.parametrize("replacement", ["runtime", "memory"])
async def test_stale_backend_rejects_all_operations(
    method,
    path,
    payload,
    replacement,
):
    app = make_app()

    original_store = app.state.store
    original_version = original_store.snapshot().version

    if replacement == "runtime":
        active_store = RuntimeConfigurationStore(KEY_PEPPER)

        active_store.publish_snapshot(ConfigSnapshot(version=1))

    else:
        active_store = make_store()

    app.state.store = active_store

    active_version = active_store.snapshot().version

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test-gateway",
        headers=HEADERS,
    ) as client:
        response = await client.request(
            method,
            path,
            json=payload,
        )

    assert response.status_code == 503

    assert response.json()["detail"] == ("Configuration backend is unavailable")

    original = original_store.snapshot()
    active = active_store.snapshot()

    assert original.version == original_version
    assert active.version == active_version

    assert original.services == {}
    assert original.routes == {}
    assert original.upstreams == {}
    assert original.api_keys == {}

    assert active.services == {}
    assert active.routes == {}
    assert active.upstreams == {}
    assert active.api_keys == {}


@pytest.mark.parametrize("method,path,payload", OPERATIONS)
@pytest.mark.parametrize("explicit_backend", [True, False])
async def test_database_mode_never_falls_back_to_memory(
    method,
    path,
    payload,
    explicit_backend,
):
    app = make_app(database_enabled=True)

    memory_store = make_store()

    app.state.store = memory_store

    if explicit_backend:
        app.state.configuration_backend = InMemoryConfigurationBackend(memory_store)

    else:
        app.state.configuration_backend = None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test-gateway",
        headers=HEADERS,
    ) as client:
        response = await client.request(
            method,
            path,
            json=payload,
        )

    assert response.status_code == 503

    snapshot = memory_store.snapshot()

    assert snapshot.version == 1
    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert snapshot.api_keys == {}


@pytest.mark.parametrize("explicit_backend", [True, False])
async def test_correct_memory_backend_remains_functional(
    explicit_backend,
):
    app = make_app()

    if not explicit_backend:
        app.state.configuration_backend = None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test-gateway",
        headers=HEADERS,
    ) as client:
        response = await client.post(
            "/admin/services",
            json={"name": "valid-memory-service"},
        )

    assert response.status_code == 201

    service_id = response.json()["id"]

    assert app.state.store.get_service(service_id) is not None
    assert app.state.store.snapshot().version == 2


async def test_correct_backend_binding_can_be_restored():
    app = make_app()

    original_store = app.state.store
    replacement_store = make_store()

    app.state.store = replacement_store

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test-gateway",
        headers=HEADERS,
    ) as client:
        rejected = await client.post(
            "/admin/services",
            json={"name": "rejected-service"},
        )

        assert rejected.status_code == 503

        app.state.configuration_backend = InMemoryConfigurationBackend(replacement_store)

        accepted = await client.post(
            "/admin/services",
            json={"name": "accepted-service"},
        )

    assert accepted.status_code == 201

    assert original_store.snapshot().services == {}

    assert replacement_store.get_service(accepted.json()["id"]) is not None

    assert replacement_store.snapshot().version == 2
