"""Integration tests for the unified PostgreSQL configuration repository."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as pytestmark  # noqa: E402

from gatex.db.repositories import (  # noqa: E402
    ApiKeyRepository,
    ConfigurationRepository,
    ConfigurationVersionError,
    RepositoryIntegrityError,
    RepositoryUnavailableError,
    RepositoryValidationError,
    RouteRepository,
    ServiceRepository,
    UpstreamRepository,
)
from gatex.models.domain import ConfigSnapshot, Route, Upstream  # noqa: E402

database = database_fixture

TEST_PEPPER = "configuration-integration-test-pepper"
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "demo-upstream"}
MAX_BIGINT = 9223372036854775807


@pytest_asyncio.fixture
async def repository(database):
    """Provide an isolated unified configuration repository."""
    pool, _ = database

    return ConfigurationRepository(
        pool=pool,
        key_pepper=TEST_PEPPER,
        allowed_hosts=ALLOWED_HOSTS,
    )


@pytest_asyncio.fixture
async def populated(repository):
    """Create a complete persistent configuration."""
    service = await repository.services.create_service(
        name="payment-service",
        description="Payment processing",
    )

    route = await repository.routes.create_route(
        service_id=service.id,
        path_prefix="/payments",
        methods=["GET", "POST"],
        required_scope="payments:read",
        rate_limit_per_minute=120,
        timeout_seconds=3.5,
        strip_prefix=True,
    )

    upstream = await repository.upstreams.create_upstream(
        service_id=service.id,
        url="http://localhost:8080",
        weight=5,
        health_path="/health",
    )

    key, raw_key = await repository.api_keys.create_api_key(
        name="payment-client",
        scopes=["payments:read"],
    )

    return service, route, upstream, key, raw_key


async def replace_history(database, snapshot):
    """Inject invalid historical data into an isolated test schema."""
    pool, _ = database

    async with pool.transaction() as connection:
        await connection.execute(
            """
            UPDATE config_versions
            SET snapshot = $1::jsonb
            WHERE version = 1
            """,
            json.dumps(snapshot),
        )


def initial_history():
    """Return a valid initial historical snapshot."""
    return {
        "version": 1,
        "services": {},
        "routes": {},
        "upstreams": {},
        "api_keys": {},
    }


# ---------------------------------------------------------
# Repository initialization
# ---------------------------------------------------------


def test_repository_initialization(repository):
    assert isinstance(repository.services, ServiceRepository)
    assert isinstance(repository.routes, RouteRepository)
    assert isinstance(repository.upstreams, UpstreamRepository)
    assert isinstance(repository.api_keys, ApiKeyRepository)


async def test_initial_version(repository):
    assert await repository.get_current_version() == 1


async def test_initial_health(repository):
    assert await repository.health_check() is True


# ---------------------------------------------------------
# Runtime configuration snapshots
# ---------------------------------------------------------


async def test_empty_runtime_snapshot(repository):
    snapshot = await repository.load_snapshot()

    assert isinstance(snapshot, ConfigSnapshot)
    assert snapshot.version == 1
    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert snapshot.api_keys == {}


async def test_complete_runtime_snapshot(repository, populated):
    service, route, upstream, key, raw_key = populated

    snapshot = await repository.load_snapshot()

    assert snapshot.version == 5
    assert snapshot.services == {service.id: service}
    assert snapshot.routes == {route.id: route}
    assert snapshot.upstreams == {upstream.id: upstream}
    assert snapshot.api_keys == {key.id: key}

    assert snapshot.api_keys[key.id].key_hash == key.key_hash
    assert snapshot.api_keys[key.id].key_hash != raw_key
    assert snapshot.upstreams[upstream.id].healthy is True


async def test_snapshot_preserves_disabled_entities(repository):
    service = await repository.services.create_service(
        "disabled-service",
        enabled=False,
    )

    route = await repository.routes.create_route(
        service_id=service.id,
        path_prefix="/disabled",
        methods=["GET"],
        enabled=False,
    )

    upstream = await repository.upstreams.create_upstream(
        service_id=service.id,
        url="http://localhost:8080",
        enabled=False,
    )

    snapshot = await repository.load_snapshot()

    assert snapshot.services[service.id].enabled is False
    assert snapshot.routes[route.id].enabled is False
    assert snapshot.upstreams[upstream.id].enabled is False


async def test_snapshot_preserves_revoked_keys(repository):
    key, raw_key = await repository.api_keys.create_api_key(
        "revoked-client"
    )

    assert await repository.api_keys.revoke_api_key(key.id)

    snapshot = await repository.load_snapshot()

    assert snapshot.api_keys[key.id].revoked is True
    assert await repository.api_keys.authenticate_key(raw_key) is None


async def test_snapshot_preserves_expired_keys(repository):
    expiration = datetime.now(timezone.utc) - timedelta(days=1)

    key, raw_key = await repository.api_keys.create_api_key(
        "expired-client",
        expires_at=expiration,
    )

    snapshot = await repository.load_snapshot()

    assert snapshot.api_keys[key.id].expires_at == expiration
    assert await repository.api_keys.authenticate_key(raw_key) is None


async def test_snapshot_reflects_service_update(repository, populated):
    service, _, _, _, _ = populated

    updated = await repository.services.update_service(
        service.id,
        name="updated-payment-service",
        enabled=False,
    )

    snapshot = await repository.load_snapshot()

    assert snapshot.version == 6
    assert snapshot.services[service.id] == updated


async def test_snapshot_reflects_cascade_deletion(repository, populated):
    service, _, _, key, _ = populated

    assert await repository.services.delete_service(service.id)

    snapshot = await repository.load_snapshot()

    assert snapshot.version == 6
    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert key.id in snapshot.api_keys


async def test_snapshot_objects_are_independent(repository):
    service = await repository.services.create_service(
        "independent-service"
    )

    first = await repository.load_snapshot()
    first.services[service.id].name = "local-mutation"

    second = await repository.load_snapshot()

    assert second.services[service.id].name == "independent-service"
    assert first.services[service.id].name == "local-mutation"


async def test_read_operations_do_not_increment_version(
    repository,
    populated,
):
    version = await repository.get_current_version()

    await repository.load_snapshot()
    await repository.load_public_snapshot()
    await repository.get_version_snapshot(version)
    await repository.list_versions()
    await repository.health_check()

    assert await repository.get_current_version() == version


# ---------------------------------------------------------
# Snapshot relationship validation
# ---------------------------------------------------------


def test_invalid_snapshot_version():
    snapshot = ConfigSnapshot(version=0)

    with pytest.raises(ConfigurationVersionError):
        ConfigurationRepository._validate_snapshot(snapshot)


def test_snapshot_with_orphan_route():
    route = Route(
        id="rte_orphan",
        service_id="svc_missing",
        path_prefix="/orphan",
    )

    snapshot = ConfigSnapshot(
        version=1,
        routes={route.id: route},
    )

    with pytest.raises(
        RepositoryIntegrityError,
        match="references a missing service",
    ):
        ConfigurationRepository._validate_snapshot(snapshot)


def test_snapshot_with_orphan_upstream():
    upstream = Upstream(
        id="ups_orphan",
        service_id="svc_missing",
        url="http://localhost:8080",
    )

    snapshot = ConfigSnapshot(
        version=1,
        upstreams={upstream.id: upstream},
    )

    with pytest.raises(
        RepositoryIntegrityError,
        match="references a missing service",
    ):
        ConfigurationRepository._validate_snapshot(snapshot)


# ---------------------------------------------------------
# Configuration version detection
# ---------------------------------------------------------


async def test_initial_snapshot_detection(repository):
    snapshot = await repository.load_snapshot_if_changed(0)

    assert snapshot is not None
    assert snapshot.version == 1


async def test_unchanged_snapshot(repository):
    assert await repository.load_snapshot_if_changed(1) is None


async def test_changed_snapshot(repository):
    service = await repository.services.create_service(
        "new-service"
    )

    snapshot = await repository.load_snapshot_if_changed(1)

    assert snapshot is not None
    assert snapshot.version == 2
    assert service.id in snapshot.services


async def test_multiple_version_changes(repository, populated):
    snapshot = await repository.load_snapshot_if_changed(1)

    assert snapshot is not None
    assert snapshot.version == 5


async def test_backward_version_detection(repository):
    with pytest.raises(
        ConfigurationVersionError,
        match="moved backwards",
    ):
        await repository.load_snapshot_if_changed(2)


@pytest.mark.parametrize(
    "known_version",
    [-1, -100, True, False, None, "1", 1.5],
)
async def test_invalid_known_version(repository, known_version):
    with pytest.raises(RepositoryValidationError):
        await repository.load_snapshot_if_changed(known_version)


async def test_version_regression_during_loading(
    repository,
    monkeypatch,
):
    monkeypatch.setattr(
        repository,
        "get_current_version",
        AsyncMock(return_value=3),
    )

    monkeypatch.setattr(
        repository,
        "load_snapshot",
        AsyncMock(return_value=ConfigSnapshot(version=2)),
    )

    with pytest.raises(
        ConfigurationVersionError,
        match="changed unexpectedly",
    ):
        await repository.load_snapshot_if_changed(1)


async def test_unchanged_version_avoids_full_snapshot(
    repository,
    monkeypatch,
):
    loader = AsyncMock()

    monkeypatch.setattr(repository, "load_snapshot", loader)

    assert await repository.load_snapshot_if_changed(1) is None

    loader.assert_not_awaited()


# ---------------------------------------------------------
# Public configuration snapshots
# ---------------------------------------------------------


async def test_empty_public_snapshot(repository):
    snapshot = await repository.load_public_snapshot()

    assert snapshot == initial_history()


async def test_public_snapshot_contains_all_entities(
    repository,
    populated,
):
    service, route, upstream, key, _ = populated

    snapshot = await repository.load_public_snapshot()

    assert snapshot["version"] == 5
    assert service.id in snapshot["services"]
    assert route.id in snapshot["routes"]
    assert upstream.id in snapshot["upstreams"]
    assert key.id in snapshot["api_keys"]


async def test_public_snapshot_excludes_credentials(
    repository,
    populated,
):
    _, _, _, key, raw_key = populated

    snapshot = await repository.load_public_snapshot()
    serialized = json.dumps(snapshot, default=str)

    record = snapshot["api_keys"][key.id]

    assert "key_hash" not in record
    assert "raw_key" not in record
    assert "api_key" not in record
    assert "pepper" not in record
    assert "key_pepper" not in record

    assert raw_key not in serialized
    assert key.key_hash not in serialized
    assert TEST_PEPPER not in serialized


async def test_public_snapshot_excludes_runtime_health(
    repository,
    populated,
):
    _, _, upstream, _, _ = populated

    snapshot = await repository.load_public_snapshot()

    assert "healthy" not in snapshot["upstreams"][upstream.id]


async def test_public_snapshot_preserves_key_metadata(
    repository,
    populated,
):
    _, _, _, key, _ = populated

    snapshot = await repository.load_public_snapshot()

    record = snapshot["api_keys"][key.id]

    assert record["id"] == key.id
    assert record["name"] == key.name
    assert record["scopes"] == key.scopes
    assert record["revoked"] is False


async def test_public_snapshot_matches_latest_history(
    repository,
    populated,
):
    public = await repository.load_public_snapshot()

    historical = await repository.get_version_snapshot(
        public["version"]
    )

    normalized = json.loads(
        json.dumps(
            public,
            default=lambda value: value.isoformat(),
        )
    )

    assert normalized == historical


# ---------------------------------------------------------
# Historical configuration snapshots
# ---------------------------------------------------------


async def test_initial_historical_snapshot(repository):
    assert await repository.get_version_snapshot(1) == initial_history()


async def test_missing_historical_snapshot(repository):
    assert await repository.get_version_snapshot(999999) is None


async def test_maximum_historical_version(repository):
    assert await repository.get_version_snapshot(MAX_BIGINT) is None


async def test_historical_snapshots_preserve_previous_state(repository):
    service = await repository.services.create_service(
        "original-service"
    )

    await repository.services.update_service(
        service.id,
        name="updated-service",
    )

    await repository.services.delete_service(service.id)

    created = await repository.get_version_snapshot(2)
    updated = await repository.get_version_snapshot(3)
    deleted = await repository.get_version_snapshot(4)

    assert created["services"][service.id]["name"] == "original-service"
    assert updated["services"][service.id]["name"] == "updated-service"
    assert deleted["services"] == {}


async def test_historical_snapshot_excludes_credentials(
    repository,
    populated,
):
    _, _, _, key, raw_key = populated

    snapshot = await repository.get_version_snapshot(5)
    serialized = json.dumps(snapshot)

    assert key.id in snapshot["api_keys"]
    assert "key_hash" not in snapshot["api_keys"][key.id]
    assert key.key_hash not in serialized
    assert raw_key not in serialized
    assert TEST_PEPPER not in serialized


@pytest.mark.parametrize(
    "version",
    [0, -1, True, False, None, "1", 1.5, MAX_BIGINT + 1],
)
async def test_invalid_historical_version(repository, version):
    with pytest.raises(RepositoryValidationError):
        await repository.get_version_snapshot(version)


@pytest.mark.parametrize(
    "invalid_version",
    [0, 2, True, "1", None],
)
async def test_historical_version_mismatch(
    repository,
    database,
    invalid_version,
):
    snapshot = initial_history()
    snapshot["version"] = invalid_version

    await replace_history(database, snapshot)

    with pytest.raises(
        ConfigurationVersionError,
        match="version mismatch",
    ):
        await repository.get_version_snapshot(1)


@pytest.mark.parametrize(
    "field",
    ["services", "routes", "upstreams", "api_keys"],
)
async def test_missing_historical_fields(
    repository,
    database,
    field,
):
    snapshot = initial_history()
    del snapshot[field]

    await replace_history(database, snapshot)

    with pytest.raises(
        RepositoryIntegrityError,
        match="Invalid historical configuration field",
    ):
        await repository.get_version_snapshot(1)


@pytest.mark.parametrize(
    "field",
    ["services", "routes", "upstreams", "api_keys"],
)
async def test_invalid_historical_field_types(
    repository,
    database,
    field,
):
    snapshot = initial_history()
    snapshot[field] = []

    await replace_history(database, snapshot)

    with pytest.raises(RepositoryIntegrityError):
        await repository.get_version_snapshot(1)


async def test_invalid_historical_api_key_record(
    repository,
    database,
):
    snapshot = initial_history()
    snapshot["api_keys"]["key_invalid"] = "invalid-record"

    await replace_history(database, snapshot)

    with pytest.raises(
        RepositoryIntegrityError,
        match="Invalid historical API key record",
    ):
        await repository.get_version_snapshot(1)


@pytest.mark.parametrize(
    "sensitive_field",
    [
        "key_hash",
        "raw_key",
        "api_key",
        "pepper",
        "key_pepper",
    ],
)
async def test_rejects_sensitive_historical_fields(
    repository,
    database,
    sensitive_field,
):
    snapshot = initial_history()

    snapshot["api_keys"]["key_invalid"] = {
        "id": "key_invalid",
        sensitive_field: "sensitive-test-value",
    }

    await replace_history(database, snapshot)

    with pytest.raises(
        RepositoryIntegrityError,
        match="contains sensitive fields",
    ):
        await repository.get_version_snapshot(1)


@pytest.mark.parametrize(
    "raw_snapshot",
    ["invalid-json", None],
)
async def test_invalid_historical_json(
    repository,
    monkeypatch,
    raw_snapshot,
):
    connection = AsyncMock()

    connection.fetchrow.return_value = {
        "version": 1,
        "snapshot": raw_snapshot,
    }

    @asynccontextmanager
    async def fake_connection():
        yield connection

    monkeypatch.setattr(
        repository,
        "_connection",
        fake_connection,
    )

    with pytest.raises(
        RepositoryIntegrityError,
        match="contains invalid JSON",
    ):
        await repository.get_version_snapshot(1)


@pytest.mark.parametrize(
    "raw_snapshot",
    ["[]", "null", '"invalid"', "123"],
)
async def test_non_object_historical_json(
    repository,
    monkeypatch,
    raw_snapshot,
):
    connection = AsyncMock()

    connection.fetchrow.return_value = {
        "version": 1,
        "snapshot": raw_snapshot,
    }

    @asynccontextmanager
    async def fake_connection():
        yield connection

    monkeypatch.setattr(
        repository,
        "_connection",
        fake_connection,
    )

    with pytest.raises(
        RepositoryIntegrityError,
        match="must be an object",
    ):
        await repository.get_version_snapshot(1)


# ---------------------------------------------------------
# Version history pagination
# ---------------------------------------------------------


async def test_initial_version_history(repository):
    versions = await repository.list_versions()

    assert len(versions) == 1
    assert versions[0]["version"] == 1
    assert versions[0]["operation"] == "initial_configuration"
    assert versions[0]["created_at"].tzinfo is not None


async def test_version_history_order(repository, populated):
    versions = await repository.list_versions()

    assert [row["version"] for row in versions] == [5, 4, 3, 2, 1]

    assert [row["operation"] for row in versions] == [
        "create_api_key",
        "create_upstream",
        "create_route",
        "create_service",
        "initial_configuration",
    ]


async def test_version_history_metadata_only(repository, populated):
    versions = await repository.list_versions()

    for version in versions:
        assert set(version) == {
            "version",
            "operation",
            "created_at",
        }


async def test_version_history_limit(repository, populated):
    versions = await repository.list_versions(limit=2)

    assert [row["version"] for row in versions] == [5, 4]


async def test_version_history_offset(repository, populated):
    versions = await repository.list_versions(
        limit=2,
        offset=2,
    )

    assert [row["version"] for row in versions] == [3, 2]


async def test_version_history_last_page(repository, populated):
    versions = await repository.list_versions(
        limit=2,
        offset=4,
    )

    assert [row["version"] for row in versions] == [1]


async def test_version_history_empty_page(repository):
    assert await repository.list_versions(offset=100) == []


async def test_version_history_maximum_limit(repository):
    versions = await repository.list_versions(limit=1000)

    assert len(versions) == 1


async def test_version_history_maximum_offset(repository):
    assert await repository.list_versions(offset=MAX_BIGINT) == []


@pytest.mark.parametrize(
    "limit",
    [0, -1, 1001, True, False, None, "10", 1.5],
)
async def test_invalid_history_limit(repository, limit):
    with pytest.raises(RepositoryValidationError):
        await repository.list_versions(limit=limit)


@pytest.mark.parametrize(
    "offset",
    [-1, True, False, None, "0", 1.5, MAX_BIGINT + 1],
)
async def test_invalid_history_offset(repository, offset):
    with pytest.raises(RepositoryValidationError):
        await repository.list_versions(offset=offset)


# ---------------------------------------------------------
# Concurrent operations and atomic snapshots
# ---------------------------------------------------------


async def test_concurrent_cross_repository_writes(repository):
    service = await repository.services.create_service(
        "concurrent-service"
    )

    route, upstream, key_result = await asyncio.gather(
        repository.routes.create_route(
            service_id=service.id,
            path_prefix="/concurrent",
            methods=["GET"],
        ),
        repository.upstreams.create_upstream(
            service_id=service.id,
            url="http://localhost:8080",
        ),
        repository.api_keys.create_api_key(
            "concurrent-client"
        ),
    )

    key, _ = key_result

    snapshot = await repository.load_snapshot()

    assert snapshot.version == 5
    assert service.id in snapshot.services
    assert route.id in snapshot.routes
    assert upstream.id in snapshot.upstreams
    assert key.id in snapshot.api_keys

    versions = await repository.list_versions()

    assert [row["version"] for row in versions] == [5, 4, 3, 2, 1]


async def test_concurrent_snapshot_reads(repository, populated):
    snapshots = await asyncio.gather(
        *[
            repository.load_snapshot()
            for _ in range(10)
        ]
    )

    assert len(snapshots) == 10

    for snapshot in snapshots:
        assert snapshot.version == 5
        assert snapshot == snapshots[0]


async def test_atomic_snapshot_during_concurrent_deletion(
    repository,
    populated,
    monkeypatch,
):
    service, route, upstream, key, _ = populated

    version_read = asyncio.Event()
    release_reader = asyncio.Event()

    original_current_version = repository._current_version

    async def paused_current_version(connection):
        version = await original_current_version(connection)

        version_read.set()

        await asyncio.wait_for(
            release_reader.wait(),
            timeout=20,
        )

        return version

    with monkeypatch.context() as patch:
        patch.setattr(
            repository,
            "_current_version",
            paused_current_version,
        )

        reader = asyncio.create_task(
            repository.load_snapshot()
        )

        try:
            await asyncio.wait_for(
                version_read.wait(),
                timeout=10,
            )

            deleted = await asyncio.wait_for(
                repository.services.delete_service(service.id),
                timeout=10,
            )

            assert deleted is True

        finally:
            release_reader.set()
            old_snapshot = await asyncio.wait_for(
                reader,
                timeout=10,
            )

    assert old_snapshot.version == 5
    assert service.id in old_snapshot.services
    assert route.id in old_snapshot.routes
    assert upstream.id in old_snapshot.upstreams
    assert key.id in old_snapshot.api_keys

    new_snapshot = await repository.load_snapshot()

    assert new_snapshot.version == 6
    assert new_snapshot.services == {}
    assert new_snapshot.routes == {}
    assert new_snapshot.upstreams == {}
    assert key.id in new_snapshot.api_keys


async def test_concurrent_writers_preserve_version_history(repository):
    await asyncio.gather(
        *[
            repository.services.create_service(
                f"version-service-{index}"
            )
            for index in range(8)
        ]
    )

    snapshot = await repository.load_snapshot()
    versions = await repository.list_versions()

    assert snapshot.version == 9
    assert len(snapshot.services) == 8

    assert [row["version"] for row in versions] == list(
        range(9, 0, -1)
    )

    for version in range(1, 10):
        historical = await repository.get_version_snapshot(version)

        assert historical["version"] == version
        assert len(historical["services"]) == version - 1


# ---------------------------------------------------------
# Database availability and persistence
# ---------------------------------------------------------


async def test_missing_version_history(repository, database):
    pool, _ = database

    async with pool.transaction() as connection:
        await connection.execute(
            "DELETE FROM config_versions"
        )

    assert await repository.health_check() is False

    with pytest.raises(ConfigurationVersionError):
        await repository.load_snapshot()

    with pytest.raises(ConfigurationVersionError):
        await repository.load_public_snapshot()

    with pytest.raises(ConfigurationVersionError):
        await repository.load_snapshot_if_changed(0)


async def test_unavailable_database_health(
    repository,
    database,
):
    pool, _ = database

    await pool.close()

    assert await repository.health_check() is False


async def test_unavailable_database_operations(
    repository,
    database,
):
    pool, _ = database

    await pool.close()

    with pytest.raises(RepositoryUnavailableError):
        await repository.load_snapshot()

    with pytest.raises(RepositoryUnavailableError):
        await repository.load_public_snapshot()

    with pytest.raises(RepositoryUnavailableError):
        await repository.get_version_snapshot(1)

    with pytest.raises(RepositoryUnavailableError):
        await repository.list_versions()

    with pytest.raises(RepositoryUnavailableError):
        await repository.load_snapshot_if_changed(0)


async def test_configuration_survives_pool_restart(
    repository,
    database,
    populated,
):
    pool, _ = database

    original = await repository.load_snapshot()

    await pool.close()
    await pool.start()

    restarted = ConfigurationRepository(
        pool=pool,
        key_pepper=TEST_PEPPER,
        allowed_hosts=ALLOWED_HOSTS,
    )

    recovered = await restarted.load_snapshot()

    assert recovered == original
    assert recovered.version == 5
    assert await restarted.health_check() is True


async def test_credentials_survive_pool_restart(
    repository,
    database,
    populated,
):
    pool, _ = database

    _, _, _, key, raw_key = populated

    await pool.close()
    await pool.start()

    restarted = ConfigurationRepository(
        pool=pool,
        key_pepper=TEST_PEPPER,
        allowed_hosts=ALLOWED_HOSTS,
    )

    authenticated = await restarted.api_keys.authenticate_key(
        raw_key
    )

    assert authenticated == key


async def test_revocation_survives_pool_restart(
    repository,
    database,
    populated,
):
    pool, _ = database

    _, _, _, key, raw_key = populated

    assert await repository.api_keys.revoke_api_key(key.id)

    await pool.close()
    await pool.start()

    restarted = ConfigurationRepository(
        pool=pool,
        key_pepper=TEST_PEPPER,
        allowed_hosts=ALLOWED_HOSTS,
    )

    snapshot = await restarted.load_snapshot()

    assert snapshot.version == 6
    assert snapshot.api_keys[key.id].revoked is True

    assert await restarted.api_keys.authenticate_key(
        raw_key
    ) is None