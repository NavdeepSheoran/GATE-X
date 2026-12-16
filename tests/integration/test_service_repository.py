
"""PostgreSQL integration tests for persistent service repositories."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import pytest_asyncio

asyncpg = pytest.importorskip("asyncpg")

from gatex.db.migrate import apply_migrations  # noqa: E402
from gatex.db.pool import DatabasePool  # noqa: E402
from gatex.db.repositories import (  # noqa: E402
    ConfigurationVersionError,
    RepositoryConflictError,
    RepositoryUnavailableError,
    RepositoryValidationError,
    ServiceRepository,
)

TEST_DATABASE_URL = os.getenv("GATEX_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="GATEX_TEST_DATABASE_URL is not configured",
)


class IsolatedDatabasePool(DatabasePool):
    """Restrict test connections to an isolated PostgreSQL schema."""

    def __init__(self, database_url: str, schema: str) -> None:
        super().__init__(
            database_url=database_url,
            min_size=1,
            max_size=5,
            acquire_timeout=10.0,
        )
        self._schema = schema

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Set the isolated search path on every connection acquisition."""
        async with super().acquire() as connection:
            await connection.execute(
                "SELECT set_config('search_path', $1, false)",
                self._schema,
            )
            yield connection


@pytest_asyncio.fixture
async def database():
    """Create a migrated, isolated database schema for each test."""

    connection = await asyncpg.connect(
        TEST_DATABASE_URL,
        timeout=10,
        command_timeout=60,
    )

    schema = f"test_{uuid4().hex}"
    created = False
    pool = None

    try:
        database_name = await connection.fetchval(
            "SELECT current_database()"
        )

        if database_name != "gatex_test":
            raise RuntimeError(
                "Repository tests must use the gatex_test database"
            )

        await connection.execute(
            f'CREATE SCHEMA "{schema}"'
        )
        created = True

        await connection.execute(
            "SELECT set_config('search_path', $1, false)",
            schema,
        )

        await apply_migrations(connection)

        pool = IsolatedDatabasePool(
            TEST_DATABASE_URL,
            schema,
        )

        await pool.start()

        yield pool, schema

    finally:
        try:
            if pool is not None:
                await pool.close()
        finally:
            try:
                if created:
                    await connection.execute(
                        "SET search_path TO public"
                    )
                    await connection.execute(
                        f'DROP SCHEMA "{schema}" CASCADE'
                    )
            finally:
                await connection.close()


@pytest_asyncio.fixture
async def repository(database):
    """Provide an isolated service repository."""
    pool, _ = database
    return ServiceRepository(pool)


@pytest.mark.asyncio
async def test_initial_configuration(repository):
    """A new repository starts with an empty configuration."""

    assert await repository.get_current_version() == 1
    assert await repository.list_services() == []


@pytest.mark.asyncio
async def test_create_service(repository):
    """Creating a service persists its complete domain model."""

    service = await repository.create_service(
        name="payment-service",
        description="Handles payment operations",
        enabled=True,
    )

    assert service.id.startswith("svc_")
    assert service.name == "payment-service"
    assert service.description == "Handles payment operations"
    assert service.enabled is True
    assert service.created_at.tzinfo is not None

    persisted = await repository.get_service(service.id)

    assert persisted == service
    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_create_disabled_service(repository):
    """Disabled services retain their configuration."""

    service = await repository.create_service(
        name="disabled-service",
        enabled=False,
    )

    persisted = await repository.get_service(service.id)

    assert persisted is not None
    assert persisted.enabled is False


@pytest.mark.asyncio
async def test_list_services(repository):
    """Listing services returns all persisted records."""

    first = await repository.create_service("first-service")
    second = await repository.create_service("second-service")

    services = await repository.list_services()

    assert len(services) == 2
    assert {service.id for service in services} == {
        first.id,
        second.id,
    }
    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_get_missing_service(repository):
    """Unknown service identifiers return None."""

    result = await repository.get_service("svc_missing")

    assert result is None
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_update_service(repository):
    """Service updates persist all requested changes."""

    service = await repository.create_service(
        name="original-service",
        description="Original description",
    )

    updated = await repository.update_service(
        service.id,
        name="updated-service",
        description="Updated description",
        enabled=False,
    )

    assert updated is not None
    assert updated.id == service.id
    assert updated.name == "updated-service"
    assert updated.description == "Updated description"
    assert updated.enabled is False
    assert updated.created_at == service.created_at

    persisted = await repository.get_service(service.id)

    assert persisted == updated
    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_partial_service_update(repository):
    """Partial updates preserve unspecified fields."""

    service = await repository.create_service(
        name="partial-service",
        description="Preserve this description",
        enabled=True,
    )

    updated = await repository.update_service(
        service.id,
        enabled=False,
    )

    assert updated is not None
    assert updated.name == service.name
    assert updated.description == service.description
    assert updated.enabled is False


@pytest.mark.asyncio
async def test_update_missing_service(repository):
    """Updating an unknown service does not increment the version."""

    result = await repository.update_service(
        "svc_missing",
        name="updated-service",
    )

    assert result is None
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_delete_service(repository):
    """Deleting a service removes its persistent record."""

    service = await repository.create_service(
        "delete-service"
    )

    deleted = await repository.delete_service(service.id)

    assert deleted is True
    assert await repository.get_service(service.id) is None
    assert await repository.list_services() == []
    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_delete_missing_service(repository):
    """Deleting an unknown service leaves configuration unchanged."""

    deleted = await repository.delete_service("svc_missing")

    assert deleted is False
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_duplicate_service_name(repository):
    """Duplicate service names are rejected atomically."""

    original = await repository.create_service(
        "duplicate-service"
    )

    with pytest.raises(RepositoryConflictError):
        await repository.create_service(
            "duplicate-service"
        )

    services = await repository.list_services()

    assert services == [original]
    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_duplicate_name_on_update(repository):
    """Conflicting service updates preserve existing records."""

    first = await repository.create_service("first-service")
    second = await repository.create_service("second-service")

    with pytest.raises(RepositoryConflictError):
        await repository.update_service(
            second.id,
            name=first.name,
        )

    persisted = await repository.get_service(second.id)

    assert persisted == second
    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["", " ", "   ", "x" * 101],
)
async def test_invalid_service_names(repository, name):
    """Invalid names cannot create configuration records."""

    with pytest.raises(RepositoryValidationError):
        await repository.create_service(name)

    assert await repository.list_services() == []
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_invalid_update_name(repository):
    """Invalid updates preserve the previous service configuration."""

    service = await repository.create_service("valid-service")

    with pytest.raises(RepositoryValidationError):
        await repository.update_service(
            service.id,
            name="   ",
        )

    assert await repository.get_service(service.id) == service
    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_configuration_history(repository, database):
    """Every successful mutation records its configuration snapshot."""

    pool, _ = database

    service = await repository.create_service("history-service")

    await repository.update_service(
        service.id,
        name="renamed-service",
    )

    await repository.delete_service(service.id)

    async with pool.acquire() as connection:
        records = await connection.fetch(
            """
            SELECT version, operation, snapshot
            FROM config_versions
            ORDER BY version
            """
        )

    assert [record["version"] for record in records] == [
        1, 2, 3, 4
    ]

    assert [record["operation"] for record in records] == [
        "initial_configuration",
        "create_service",
        "update_service",
        "delete_service",
    ]

    created_snapshot = json.loads(records[1]["snapshot"])
    updated_snapshot = json.loads(records[2]["snapshot"])
    deleted_snapshot = json.loads(records[3]["snapshot"])

    assert created_snapshot["version"] == 2
    assert created_snapshot["services"][service.id]["name"] == (
        "history-service"
    )

    assert updated_snapshot["version"] == 3
    assert updated_snapshot["services"][service.id]["name"] == (
        "renamed-service"
    )

    assert deleted_snapshot["version"] == 4
    assert deleted_snapshot["services"] == {}


@pytest.mark.asyncio
async def test_snapshot_excludes_sensitive_fields(
    repository,
    database,
):
    """Configuration history excludes API key hashes and runtime health."""

    pool, _ = database

    service = await repository.create_service("secure-service")

    async with pool.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO api_keys (id, name, key_hash)
            VALUES ($1, $2, $3)
            """,
            "key_test",
            "test-key",
            "sensitive-test-hash",
        )

        await connection.execute(
            """
            INSERT INTO upstreams (id, service_id, url)
            VALUES ($1, $2, $3)
            """,
            "ups_test",
            service.id,
            "http://localhost:8080",
        )

    await repository.update_service(
        service.id,
        description="Snapshot security test",
    )

    async with pool.acquire() as connection:
        raw_snapshot = await connection.fetchval(
            """
            SELECT snapshot
            FROM config_versions
            ORDER BY version DESC
            LIMIT 1
            """
        )

    snapshot = json.loads(raw_snapshot)

    assert "key_hash" not in snapshot["api_keys"]["key_test"]
    assert "api_key" not in snapshot["api_keys"]["key_test"]
    assert "sensitive-test-hash" not in raw_snapshot
    assert "healthy" not in snapshot["upstreams"]["ups_test"]


@pytest.mark.asyncio
async def test_service_cascade_deletion(repository, database):
    """Service deletion removes dependent routes and upstreams."""

    pool, _ = database

    service = await repository.create_service("cascade-service")

    async with pool.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO routes (id, service_id, path_prefix)
            VALUES ($1, $2, $3)
            """,
            "rte_test",
            service.id,
            "/cascade",
        )

        await connection.execute(
            """
            INSERT INTO upstreams (id, service_id, url)
            VALUES ($1, $2, $3)
            """,
            "ups_test",
            service.id,
            "http://localhost:8080",
        )

    assert await repository.delete_service(service.id) is True

    async with pool.acquire() as connection:
        route_count = await connection.fetchval(
            "SELECT COUNT(*) FROM routes WHERE service_id = $1",
            service.id,
        )

        upstream_count = await connection.fetchval(
            "SELECT COUNT(*) FROM upstreams WHERE service_id = $1",
            service.id,
        )

        raw_snapshot = await connection.fetchval(
            """
            SELECT snapshot
            FROM config_versions
            ORDER BY version DESC
            LIMIT 1
            """
        )

    snapshot = json.loads(raw_snapshot)

    assert route_count == 0
    assert upstream_count == 0
    assert snapshot["routes"] == {}
    assert snapshot["upstreams"] == {}


@pytest.mark.asyncio
async def test_transaction_rollback(
    repository,
    monkeypatch,
):
    """Snapshot failures roll back the entire configuration mutation."""

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated snapshot failure")

    monkeypatch.setattr(
        "gatex.db.repositories.services.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated snapshot failure",
    ):
        await repository.create_service("rollback-service")

    assert await repository.list_services() == []
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_concurrent_service_creation(repository, database):
    """Concurrent writers produce unique sequential versions."""

    pool, _ = database

    results = await asyncio.gather(
        *[
            repository.create_service(f"concurrent-service-{index}")
            for index in range(10)
        ]
    )

    assert len(results) == 10
    assert len({service.id for service in results}) == 10
    assert len(await repository.list_services()) == 10
    assert await repository.get_current_version() == 11

    async with pool.acquire() as connection:
        versions = await connection.fetch(
            """
            SELECT version
            FROM config_versions
            ORDER BY version
            """
        )

    assert [row["version"] for row in versions] == list(
        range(1, 12)
    )


@pytest.mark.asyncio
async def test_concurrent_duplicate_creation(repository):
    """Only one concurrent writer can create a duplicate service."""

    results = await asyncio.gather(
        *[
            repository.create_service("concurrent-duplicate")
            for _ in range(5)
        ],
        return_exceptions=True,
    )

    successful = [
        result
        for result in results
        if not isinstance(result, BaseException)
    ]

    conflicts = [
        result
        for result in results
        if isinstance(result, RepositoryConflictError)
    ]

    assert len(successful) == 1
    assert len(conflicts) == 4
    assert len(await repository.list_services()) == 1
    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_persistence_across_pool_restart(database):
    """Persistent configuration survives connection pool restarts."""

    pool, _ = database

    repository = ServiceRepository(pool)

    service = await repository.create_service(
        "persistent-service"
    )

    await pool.close()
    await pool.start()

    restarted_repository = ServiceRepository(pool)

    persisted = await restarted_repository.get_service(
        service.id
    )

    assert persisted == service
    assert await restarted_repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_uninitialized_pool():
    """Repository operations reject an unavailable connection pool."""

    pool = DatabasePool(
        database_url=TEST_DATABASE_URL,
        min_size=1,
        max_size=2,
    )

    repository = ServiceRepository(pool)

    with pytest.raises(RepositoryUnavailableError):
        await repository.list_services()

    with pytest.raises(RepositoryUnavailableError):
        await repository.create_service("unavailable-service")


@pytest.mark.asyncio
async def test_missing_version_history(repository, database):
    """Missing configuration history prevents new mutations."""

    pool, _ = database

    async with pool.transaction() as connection:
        await connection.execute(
            "DELETE FROM config_versions"
        )

    with pytest.raises(ConfigurationVersionError):
        await repository.get_current_version()

    with pytest.raises(ConfigurationVersionError):
        await repository.create_service("invalid-history-service")

    assert await repository.list_services() == []
