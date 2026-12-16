"""Real PostgreSQL integration tests for the persistent Admin API."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from gatex.admin.manager import (
    ConfigurationManager,
    PersistentConfigurationBackend,
)
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.config import Settings
from gatex.main import create_app

pytest.importorskip("asyncpg")

from test_service_repository import (  # noqa: E402
    database as database_fixture,
)
from test_service_repository import (  # noqa: E402
    pytestmark as database_pytestmark,
)

from gatex.db.repositories.configuration import (  # noqa: E402
    ConfigurationRepository,
)

database = database_fixture
pytestmark = database_pytestmark

ADMIN_TOKEN = "persistent-integration-admin"
KEY_PEPPER = "persistent-integration-pepper"

HEADERS = {"X-Admin-Token": ADMIN_TOKEN}

ALLOWED_HOSTS = {"localhost", "127.0.0.1"}


@pytest_asyncio.fixture
async def gateway(database):  # noqa: F811
    """Connect the real persistent backend to an isolated Admin API."""

    pool, schema = database

    repository = ConfigurationRepository(
        pool=pool,
        key_pepper=KEY_PEPPER,
        allowed_hosts=ALLOWED_HOSTS,
    )

    runtime = RuntimeConfigurationStore(KEY_PEPPER)

    manager = ConfigurationManager(
        repository=repository,
        publisher=runtime,
    )

    await manager.initialize()

    backend = PersistentConfigurationBackend(
        repository=repository,
        manager=manager,
    )

    settings = Settings(
        database_enabled=False,
        admin_token=ADMIN_TOKEN,
        key_pepper=KEY_PEPPER,
        allowed_upstream_hosts="localhost,127.0.0.1",
    )

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    app.state.store = runtime
    app.state.configuration_backend = backend

    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://persistent-gateway",
            headers=HEADERS,
        ) as client:
            yield client, repository, runtime, manager, pool, schema
    finally:
        await manager.shutdown()


async def create_service(client, name="persistent-service"):
    """Create a service through the actual HTTP endpoint."""

    response = await client.post(
        "/admin/services",
        json={"name": name},
    )

    assert response.status_code == 201, response.text

    return response.json()


async def create_route(client, service_id):
    """Create a persistent route through the Admin API."""

    response = await client.post(
        "/admin/routes",
        json={
            "service_id": service_id,
            "path_prefix": "/api/persistent",
            "methods": ["GET", "POST"],
            "required_scope": "read",
            "rate_limit_per_minute": 250,
            "timeout_seconds": 3.0,
            "strip_prefix": True,
            "auth_required": True,
        },
    )

    assert response.status_code == 201, response.text

    return response.json()


async def create_upstream(client, service_id):
    """Create a persistent upstream through the Admin API."""

    response = await client.post(
        "/admin/upstreams",
        json={
            "service_id": service_id,
            "url": "http://localhost:8080",
            "weight": 5,
            "health_path": "/ready",
        },
    )

    assert response.status_code == 201, response.text

    return response.json()


async def create_key(client, name="persistent-client", **fields):
    """Create an API key through the actual HTTP endpoint."""

    response = await client.post(
        "/admin/api-keys",
        json={"name": name, "scopes": ["read"], **fields},
    )

    assert response.status_code == 201, response.text
    assert response.headers["Cache-Control"] == "no-store"

    return response.json()


async def assert_consistent(gateway, expected_version):
    """Verify agreement between PostgreSQL, manager and runtime."""

    _, repository, runtime, manager, _, _ = gateway

    persisted = await repository.load_snapshot()
    published = runtime.snapshot()

    assert manager.is_initialized
    assert manager.is_available

    assert persisted.version == expected_version
    assert published.version == expected_version
    assert manager.version == expected_version

    assert persisted.services == published.services
    assert persisted.routes == published.routes
    assert persisted.api_keys == published.api_keys

    assert set(persisted.upstreams) == set(published.upstreams)

    for upstream_id, upstream in persisted.upstreams.items():
        current = published.upstreams[upstream_id]

        assert current.id == upstream.id
        assert current.service_id == upstream.service_id
        assert current.url == upstream.url
        assert current.weight == upstream.weight
        assert current.health_path == upstream.health_path
        assert current.enabled == upstream.enabled

    history = await repository.get_version_snapshot(
        expected_version,
    )

    assert history is not None
    assert history == await repository.load_public_snapshot()

    return published


async def test_database_isolation(gateway):
    """Never run persistent integration tests against the main database."""

    _, _, _, _, pool, schema = gateway

    async with pool.acquire() as connection:
        assert await connection.fetchval("SELECT current_database()") == "gatex_test"

        assert await connection.fetchval("SELECT current_schema()") == schema

    assert schema.startswith("test_")


async def test_initial_persistent_health(gateway):
    client, _, _, _, _, _ = gateway

    response = await client.get("/admin/health")

    assert response.status_code == 200
    assert response.json()["snapshot_version"] == 1

    snapshot = await assert_consistent(gateway, 1)

    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert snapshot.api_keys == {}


async def test_persistent_service_creation(gateway):
    client, repository, _, _, _, _ = gateway

    service = await create_service(client)

    persisted = await repository.services.get_service(
        service["id"],
    )

    assert persisted is not None
    assert persisted.name == service["name"]

    snapshot = await assert_consistent(gateway, 2)

    assert snapshot.services[service["id"]] == persisted


async def test_persistent_service_listing(gateway):
    client, _, _, _, _, _ = gateway

    first = await create_service(client, "first-service")
    second = await create_service(client, "second-service")

    response = await client.get("/admin/services")

    assert response.status_code == 200

    assert {service["id"] for service in response.json()} == {first["id"], second["id"]}

    await assert_consistent(gateway, 3)


async def test_persistent_service_update(gateway):
    client, _, _, _, _, _ = gateway

    service = await create_service(client)

    response = await client.patch(
        f"/admin/services/{service['id']}",
        json={
            "name": "renamed-service",
            "description": "Updated persistent configuration",
            "enabled": False,
        },
    )

    assert response.status_code == 200

    snapshot = await assert_consistent(gateway, 3)

    updated = snapshot.services[service["id"]]

    assert updated.name == "renamed-service"
    assert updated.description == "Updated persistent configuration"
    assert updated.enabled is False


async def test_persistent_service_deletion(gateway):
    client, repository, _, _, _, _ = gateway

    service = await create_service(client)

    response = await client.delete(
        f"/admin/services/{service['id']}",
    )

    assert response.status_code == 204
    assert response.content == b""

    assert (
        await repository.services.get_service(
            service["id"],
        )
        is None
    )

    snapshot = await assert_consistent(gateway, 3)

    assert snapshot.services == {}


async def test_persistent_cascade_deletion(gateway):
    client, _, _, _, _, _ = gateway

    service = await create_service(client)

    await create_route(client, service["id"])
    await create_upstream(client, service["id"])

    await assert_consistent(gateway, 4)

    response = await client.delete(
        f"/admin/services/{service['id']}",
    )

    assert response.status_code == 204

    snapshot = await assert_consistent(gateway, 5)

    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_missing_service_preserves_version(gateway, method):
    client, _, _, _, _, _ = gateway

    response = await client.request(
        method,
        "/admin/services/svc_missing",
        json={"enabled": False} if method == "PATCH" else None,
    )

    assert response.status_code == 404

    await assert_consistent(gateway, 1)


async def test_duplicate_service_preserves_configuration(gateway):
    client, _, _, _, _, _ = gateway

    original = await create_service(client)

    response = await client.post(
        "/admin/services",
        json={"name": original["name"]},
    )

    assert response.status_code == 409

    snapshot = await assert_consistent(gateway, 2)

    assert set(snapshot.services) == {original["id"]}


async def test_conflicting_update_is_atomic(gateway):
    client, _, _, _, _, _ = gateway

    first = await create_service(client, "first-service")
    second = await create_service(client, "second-service")

    response = await client.patch(
        f"/admin/services/{second['id']}",
        json={
            "name": first["name"],
            "enabled": False,
        },
    )

    assert response.status_code == 409

    snapshot = await assert_consistent(gateway, 3)

    assert snapshot.services[second["id"]].name == "second-service"
    assert snapshot.services[second["id"]].enabled is True


async def test_persistent_route_publication(gateway):
    client, _, _, _, _, _ = gateway

    service = await create_service(client)
    route = await create_route(client, service["id"])

    snapshot = await assert_consistent(gateway, 3)

    published = snapshot.routes[route["id"]]

    assert published.service_id == service["id"]
    assert published.path_prefix == "/api/persistent"
    assert published.methods == ["GET", "POST"]
    assert published.required_scope == "read"
    assert published.rate_limit_per_minute == 250
    assert published.timeout_seconds == 3.0
    assert published.strip_prefix is True
    assert published.auth_required is True


@pytest.mark.parametrize("methods", [["GET"], ["ANY"], ["*"]])
async def test_persistent_route_conflict(gateway, methods):
    client, _, _, _, _, _ = gateway

    service = await create_service(client)

    original = await create_route(client, service["id"])

    response = await client.post(
        "/admin/routes",
        json={
            "service_id": service["id"],
            "path_prefix": "/api/persistent",
            "methods": methods,
        },
    )

    assert response.status_code == 400

    snapshot = await assert_consistent(gateway, 3)

    assert set(snapshot.routes) == {original["id"]}


async def test_persistent_upstream_publication(gateway):
    client, _, _, _, _, _ = gateway

    service = await create_service(client)

    upstream = await create_upstream(client, service["id"])

    assert upstream["healthy"] is False

    snapshot = await assert_consistent(gateway, 3)

    published = snapshot.upstreams[upstream["id"]]

    assert published.url == "http://localhost:8080"
    assert published.weight == 5
    assert published.health_path == "/ready"
    assert published.healthy is False


async def test_upstream_health_survives_configuration_write(gateway):
    client, _, runtime, _, _, _ = gateway

    service = await create_service(client)
    upstream = await create_upstream(client, service["id"])

    runtime.set_upstream_health(
        upstream["id"],
        True,
        expected_generation=runtime.generation,
    )

    await create_service(client, "another-service")

    snapshot = await assert_consistent(gateway, 4)

    assert snapshot.upstreams[upstream["id"]].healthy is True

    response = await client.get("/admin/health")

    assert response.status_code == 200
    assert response.json()["upstreams_healthy"] == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://untrusted.example",
        "ftp://localhost",
        "http://user:password@localhost",
    ],
)
async def test_invalid_upstream_preserves_configuration(gateway, url):
    client, _, _, _, _, _ = gateway

    service = await create_service(client)

    response = await client.post(
        "/admin/upstreams",
        json={
            "service_id": service["id"],
            "url": url,
        },
    )

    assert response.status_code == 400

    snapshot = await assert_consistent(gateway, 2)

    assert snapshot.upstreams == {}


async def test_persistent_api_key_authentication(gateway):
    client, repository, runtime, _, _, _ = gateway

    created = await create_key(client)

    raw_key = created["api_key"]

    snapshot = await assert_consistent(gateway, 2)

    record = snapshot.api_keys[created["id"]]

    assert raw_key.startswith("gx_live_")
    assert record.key_hash != raw_key
    assert record.scopes == ["read"]
    assert record.revoked is False

    authenticated = runtime.authenticate_key(raw_key)

    assert authenticated is not None
    assert authenticated.id == record.id

    persisted = await repository.api_keys.authenticate_key(raw_key)

    assert persisted is not None
    assert persisted.id == record.id

    assert runtime.authenticate_key("gx_live_invalid") is None


async def test_persistent_api_key_revocation(gateway):
    client, repository, runtime, _, _, _ = gateway

    created = await create_key(client)

    raw_key = created["api_key"]

    assert runtime.authenticate_key(raw_key) is not None

    response = await client.delete(
        f"/admin/api-keys/{created['id']}",
    )

    assert response.status_code == 204

    snapshot = await assert_consistent(gateway, 3)

    assert snapshot.api_keys[created["id"]].revoked is True

    assert runtime.authenticate_key(raw_key) is None

    assert (
        await repository.api_keys.authenticate_key(
            raw_key,
        )
        is None
    )


async def test_missing_key_revocation_preserves_version(gateway):
    client, _, _, _, _, _ = gateway

    response = await client.delete(
        "/admin/api-keys/key_missing",
    )

    assert response.status_code == 404

    await assert_consistent(gateway, 1)


async def test_repeated_key_revocation_preserves_version(gateway):
    client, _, _, _, _, _ = gateway

    created = await create_key(client)

    path = f"/admin/api-keys/{created['id']}"

    assert (await client.delete(path)).status_code == 204
    assert (await client.delete(path)).status_code == 404

    await assert_consistent(gateway, 3)


@pytest.mark.parametrize("expired", [True, False])
async def test_persistent_api_key_expiration(gateway, expired):
    client, repository, runtime, _, _, _ = gateway

    now = datetime.now(timezone.utc)

    expires_at = now + timedelta(
        days=-1 if expired else 1,
    )

    created = await create_key(
        client,
        expires_at=expires_at.isoformat(),
    )

    raw_key = created["api_key"]

    runtime_result = runtime.authenticate_key(raw_key)

    database_result = await repository.api_keys.authenticate_key(
        raw_key,
    )

    assert (runtime_result is None) == expired
    assert (database_result is None) == expired

    await assert_consistent(gateway, 2)


async def test_history_excludes_credentials(gateway):
    client, repository, runtime, _, _, _ = gateway

    created = await create_key(client)

    record = runtime.snapshot().api_keys[created["id"]]

    await create_service(client)

    for version in (2, 3):
        history = await repository.get_version_snapshot(version)

        assert history is not None

        serialized = json.dumps(history)

        assert created["api_key"] not in serialized
        assert record.key_hash not in serialized
        assert KEY_PEPPER not in serialized
        assert ADMIN_TOKEN not in serialized

        public_key = history["api_keys"][created["id"]]

        assert "key_hash" not in public_key
        assert "api_key" not in public_key
        assert "raw_key" not in public_key

    await assert_consistent(gateway, 3)


async def test_unauthorized_write_never_reaches_database(gateway):
    client, _, _, _, _, _ = gateway

    response = await client.post(
        "/admin/services",
        headers={"X-Admin-Token": "incorrect-token"},
        json={"name": "unauthorized-service"},
    )

    assert response.status_code == 401

    snapshot = await assert_consistent(gateway, 1)

    assert snapshot.services == {}


async def test_concurrent_persistent_service_creation(gateway):
    client, repository, _, _, _, _ = gateway

    responses = await asyncio.gather(
        *[
            client.post(
                "/admin/services",
                json={"name": f"concurrent-service-{index}"},
            )
            for index in range(12)
        ]
    )

    assert all(response.status_code == 201 for response in responses)

    ids = {response.json()["id"] for response in responses}

    assert len(ids) == 12

    snapshot = await assert_consistent(gateway, 13)

    assert set(snapshot.services) == ids

    versions = await repository.list_versions(limit=100)

    assert [record["version"] for record in versions] == list(range(13, 0, -1))


async def test_concurrent_duplicate_writes(gateway):
    client, _, _, _, _, _ = gateway

    responses = await asyncio.gather(
        *[
            client.post(
                "/admin/services",
                json={"name": "concurrent-duplicate"},
            )
            for _ in range(8)
        ]
    )

    statuses = [response.status_code for response in responses]

    assert statuses.count(201) == 1
    assert statuses.count(409) == 7

    snapshot = await assert_consistent(gateway, 2)

    assert len(snapshot.services) == 1


async def test_concurrent_api_key_creation(gateway):
    client, _, runtime, _, _, _ = gateway

    results = await asyncio.gather(
        *[create_key(client, name=f"client-{index}") for index in range(8)]
    )

    assert len({item["id"] for item in results}) == 8
    assert len({item["api_key"] for item in results}) == 8

    await assert_consistent(gateway, 9)

    for item in results:
        authenticated = runtime.authenticate_key(
            item["api_key"],
        )

        assert authenticated is not None
        assert authenticated.id == item["id"]


async def test_failed_version_write_rolls_back(gateway, monkeypatch):
    client, _, _, _, _, _ = gateway

    await create_service(client, "existing-service")

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated transaction failure")

    monkeypatch.setattr(
        "gatex.db.repositories.services.record_configuration_version",
        fail_versioning,
    )

    response = await client.post(
        "/admin/services",
        json={"name": "rollback-service"},
    )

    assert response.status_code == 500
    assert response.json()["detail"] == (
        "Internal configuration error. Verify configuration before retrying."
    )
    assert "Simulated transaction failure" not in response.text

    snapshot = await assert_consistent(gateway, 2)

    assert {service.name for service in snapshot.services.values()} == {"existing-service"}


async def test_committed_write_publication_failure(gateway, monkeypatch):
    client, repository, runtime, manager, _, _ = gateway

    original_load = repository.load_snapshot

    async def fail_snapshot():
        raise RuntimeError("Simulated publication failure")

    monkeypatch.setattr(
        repository,
        "load_snapshot",
        fail_snapshot,
    )

    response = await client.post(
        "/admin/services",
        json={"name": "committed-service"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Configuration publication failed. "
        "The change may already be committed. "
        "Verify configuration before retrying."
    )
    assert "Simulated publication failure" not in response.text

    assert not manager.is_available

    assert await repository.get_current_version() == 2

    persisted = await repository.services.list_services()

    assert len(persisted) == 1
    assert persisted[0].name == "committed-service"

    response = await client.get("/admin/health")

    assert response.status_code == 503

    monkeypatch.setattr(
        repository,
        "load_snapshot",
        original_load,
    )

    await manager.refresh()

    snapshot = await assert_consistent(gateway, 2)

    assert snapshot.services[persisted[0].id].name == ("committed-service")

    assert runtime.snapshot().version == 2


async def test_recovery_with_fresh_runtime(gateway):
    client, repository, _, _, pool, _ = gateway

    service = await create_service(client)

    route = await create_route(client, service["id"])
    upstream = await create_upstream(client, service["id"])
    key = await create_key(client)

    await assert_consistent(gateway, 5)

    await pool.close()
    await pool.start()

    recovered_repository = ConfigurationRepository(
        pool=pool,
        key_pepper=KEY_PEPPER,
        allowed_hosts=ALLOWED_HOSTS,
    )

    recovered_runtime = RuntimeConfigurationStore(KEY_PEPPER)

    recovered_manager = ConfigurationManager(
        repository=recovered_repository,
        publisher=recovered_runtime,
    )

    try:
        await recovered_manager.initialize()

        snapshot = recovered_runtime.snapshot()

        assert recovered_manager.version == 5
        assert snapshot.version == 5

        assert service["id"] in snapshot.services
        assert route["id"] in snapshot.routes
        assert upstream["id"] in snapshot.upstreams
        assert key["id"] in snapshot.api_keys

        assert snapshot.upstreams[upstream["id"]].healthy is False

        authenticated = recovered_runtime.authenticate_key(
            key["api_key"],
        )

        assert authenticated is not None
        assert authenticated.id == key["id"]

        assert await repository.get_current_version() == 5

    finally:
        await recovered_manager.shutdown()


async def test_revoked_key_remains_revoked_after_recovery(gateway):
    client, repository, _, _, _, _ = gateway

    key = await create_key(client)

    response = await client.delete(
        f"/admin/api-keys/{key['id']}",
    )

    assert response.status_code == 204

    recovered_runtime = RuntimeConfigurationStore(KEY_PEPPER)

    recovered_manager = ConfigurationManager(
        repository=repository,
        publisher=recovered_runtime,
    )

    try:
        await recovered_manager.initialize()

        assert recovered_runtime.snapshot().version == 3

        assert (
            recovered_runtime.authenticate_key(
                key["api_key"],
            )
            is None
        )

        assert recovered_runtime.snapshot().api_keys[key["id"]].revoked is True

    finally:
        await recovered_manager.shutdown()


async def test_persistent_reads_blocked_after_publication_failure(
    gateway,
    monkeypatch,
):
    client, repository, _, manager, _, _ = gateway

    original_load = repository.load_snapshot

    async def fail_snapshot():
        raise RuntimeError("Private publication failure")

    monkeypatch.setattr(
        repository,
        "load_snapshot",
        fail_snapshot,
    )

    response = await client.post(
        "/admin/services",
        json={"name": "committed-unpublished-service"},
    )

    assert response.status_code == 503
    assert not manager.is_available

    assert await repository.get_current_version() == 2

    response = await client.get("/admin/services")

    assert response.status_code == 503

    response = await client.post(
        "/admin/services",
        json={"name": "blocked-service"},
    )

    assert response.status_code == 503

    assert await repository.get_current_version() == 2

    monkeypatch.setattr(
        repository,
        "load_snapshot",
        original_load,
    )

    await manager.refresh()

    assert manager.is_available

    response = await client.get("/admin/services")

    assert response.status_code == 200

    assert {service["name"] for service in response.json()} == {"committed-unpublished-service"}

    await assert_consistent(gateway, 2)


async def test_uncertain_commit_reconciles_without_retry(
    gateway,
    monkeypatch,
):
    from gatex.db.repositories.exceptions import (
        RepositoryUnavailableError,
    )

    client, repository, _, manager, _, _ = gateway

    original_create = repository.services.create_service

    attempts = 0

    async def commit_then_fail(*args, **kwargs):
        nonlocal attempts

        attempts += 1

        await original_create(*args, **kwargs)

        raise RepositoryUnavailableError("Simulated connection loss after commit")

    monkeypatch.setattr(
        repository.services,
        "create_service",
        commit_then_fail,
    )

    response = await client.post(
        "/admin/services",
        json={"name": "uncertain-commit-service"},
    )

    assert response.status_code == 503
    assert attempts == 1

    assert manager.is_available

    assert "write outcome may be uncertain" in (response.json()["detail"])

    snapshot = await assert_consistent(gateway, 2)

    assert {service.name for service in snapshot.services.values()} == {"uncertain-commit-service"}

    response = await client.get("/admin/services")

    assert response.status_code == 200
    assert len(response.json()) == 1


async def test_cancelled_write_requires_reconciliation(
    gateway,
    monkeypatch,
):
    client, repository, _, manager, _, _ = gateway

    original_create = repository.services.create_service

    async def commit_then_cancel(*args, **kwargs):
        await original_create(*args, **kwargs)

        raise asyncio.CancelledError()

    monkeypatch.setattr(
        repository.services,
        "create_service",
        commit_then_cancel,
    )

    with pytest.raises(asyncio.CancelledError):
        await client.post(
            "/admin/services",
            json={"name": "cancelled-commit-service"},
        )

    assert not manager.is_available

    assert await repository.get_current_version() == 2

    response = await client.get("/admin/services")

    assert response.status_code == 503

    monkeypatch.setattr(
        repository.services,
        "create_service",
        original_create,
    )

    await manager.refresh()

    snapshot = await assert_consistent(gateway, 2)

    assert {service.name for service in snapshot.services.values()} == {"cancelled-commit-service"}


async def test_managed_read_waits_for_configuration_publication(
    gateway,
    monkeypatch,
):
    client, repository, _, manager, _, _ = gateway

    original_load = repository.load_snapshot

    publication_started = asyncio.Event()
    allow_publication = asyncio.Event()
    read_started = asyncio.Event()

    async def delayed_snapshot():
        publication_started.set()

        await allow_publication.wait()

        return await original_load()

    monkeypatch.setattr(
        repository,
        "load_snapshot",
        delayed_snapshot,
    )

    original_read = repository.services.list_services

    async def tracked_read():
        read_started.set()

        return await original_read()

    monkeypatch.setattr(
        repository.services,
        "list_services",
        tracked_read,
    )

    write_task = asyncio.create_task(
        client.post(
            "/admin/services",
            json={"name": "pending-publication-service"},
        )
    )

    read_task = None

    try:
        await asyncio.wait_for(
            publication_started.wait(),
            timeout=10,
        )

        assert not manager.is_available

        read_task = asyncio.create_task(client.get("/admin/services"))

        await asyncio.sleep(0.05)

        assert not read_started.is_set()
        assert not read_task.done()

        allow_publication.set()

        write_response, read_response = await asyncio.wait_for(
            asyncio.gather(write_task, read_task),
            timeout=10,
        )

        assert write_response.status_code == 201
        assert read_response.status_code == 200

        assert read_started.is_set()

        assert {service["name"] for service in read_response.json()} == {
            "pending-publication-service"
        }

        await assert_consistent(gateway, 2)

    finally:
        allow_publication.set()

        tasks = [write_task]

        if read_task is not None:
            tasks.append(read_task)

        for task in tasks:
            if not task.done():
                task.cancel()

        await asyncio.gather(
            *tasks,
            return_exceptions=True,
        )
