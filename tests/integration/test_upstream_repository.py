"""PostgreSQL integration tests for persistent upstream repositories."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as pytestmark  # noqa: E402

from gatex.db.repositories import (  # noqa: E402
    RepositoryNotFoundError,
    RepositoryUnavailableError,
    RepositoryValidationError,
    ServiceRepository,
    UpstreamRepository,
)

database = database_fixture

ALLOWED_HOSTS = {
    "localhost",
    "127.0.0.1",
    "demo-service-1",
    "demo-service-2",
    "demo-service-3",
}


@pytest_asyncio.fixture
async def upstream_repository(database):
    """Provide an isolated upstream repository."""
    pool, _ = database
    return UpstreamRepository(pool, ALLOWED_HOSTS)


@pytest_asyncio.fixture
async def service_repository(database):
    """Provide an isolated service repository."""
    pool, _ = database
    return ServiceRepository(pool)


@pytest_asyncio.fixture
async def service(service_repository):
    """Create a service for upstream integration tests."""
    return await service_repository.create_service(
        "upstream-test-service"
    )


@pytest.mark.asyncio
async def test_initial_upstreams(upstream_repository):
    """A new configuration contains no upstreams."""

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_create_upstream(upstream_repository, service):
    """Create and retrieve a persistent upstream."""

    upstream = await upstream_repository.create_upstream(
        service_id=service.id,
        url="http://demo-service-1:8000",
    )

    assert upstream.id.startswith("ups_")
    assert upstream.service_id == service.id
    assert upstream.url == "http://demo-service-1:8000"
    assert upstream.weight == 1
    assert upstream.health_path == "/health"
    assert upstream.enabled is True
    assert upstream.healthy is True

    persisted = await upstream_repository.get_upstream(
        upstream.id
    )

    assert persisted == upstream
    assert await upstream_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_create_custom_upstream(
    upstream_repository,
    service,
):
    """Persist custom upstream configuration."""

    upstream = await upstream_repository.create_upstream(
        service_id=service.id,
        url="https://demo-service-2:8443",
        weight=75,
        health_path="/api/status",
        enabled=False,
    )

    persisted = await upstream_repository.get_upstream(
        upstream.id
    )

    assert persisted == upstream
    assert persisted.weight == 75
    assert persisted.health_path == "/api/status"
    assert persisted.enabled is False
    assert persisted.healthy is True


@pytest.mark.asyncio
async def test_normalize_upstream_url(
    upstream_repository,
    service,
):
    """Remove trailing slashes from upstream URLs."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080///",
    )

    assert upstream.url == "http://localhost:8080"


@pytest.mark.asyncio
async def test_upstream_url_with_base_path(
    upstream_repository,
    service,
):
    """Allow an upstream URL with a base path."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080/api/v1/",
    )

    assert upstream.url == "http://localhost:8080/api/v1"


@pytest.mark.asyncio
async def test_missing_service(upstream_repository):
    """Reject upstreams referencing nonexistent services."""

    with pytest.raises(RepositoryNotFoundError):
        await upstream_repository.create_upstream(
            "svc_missing",
            "http://localhost:8080",
        )

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_get_missing_upstream(upstream_repository):
    """Unknown upstream identifiers return None."""

    assert await upstream_repository.get_upstream(
        "ups_missing"
    ) is None


@pytest.mark.asyncio
async def test_list_upstreams(
    upstream_repository,
    service,
):
    """Return all persisted upstreams."""

    first = await upstream_repository.create_upstream(
        service.id,
        "http://demo-service-1:8000",
    )

    second = await upstream_repository.create_upstream(
        service.id,
        "http://demo-service-2:8000",
    )

    upstreams = await upstream_repository.list_upstreams()

    assert len(upstreams) == 2
    assert {upstream.id for upstream in upstreams} == {
        first.id,
        second.id,
    }


@pytest.mark.asyncio
async def test_list_upstreams_by_service(
    upstream_repository,
    service_repository,
    service,
):
    """Filter upstreams by service identifier."""

    second_service = await service_repository.create_service(
        "second-upstream-service"
    )

    first = await upstream_repository.create_upstream(
        service.id,
        "http://demo-service-1:8000",
    )

    second = await upstream_repository.create_upstream(
        second_service.id,
        "http://demo-service-2:8000",
    )

    assert await upstream_repository.list_upstreams(
        service.id
    ) == [first]

    assert await upstream_repository.list_upstreams(
        second_service.id
    ) == [second]

    assert await upstream_repository.list_upstreams(
        "svc_missing"
    ) == []


@pytest.mark.asyncio
async def test_update_upstream(
    upstream_repository,
    service,
):
    """Update all persistent upstream fields."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://demo-service-1:8000",
    )

    updated = await upstream_repository.update_upstream(
        upstream.id,
        url="https://demo-service-2:8443/",
        weight=50,
        health_path="/ready",
        enabled=False,
    )

    assert updated is not None
    assert updated.id == upstream.id
    assert updated.service_id == service.id
    assert updated.url == "https://demo-service-2:8443"
    assert updated.weight == 50
    assert updated.health_path == "/ready"
    assert updated.enabled is False

    assert await upstream_repository.get_upstream(
        upstream.id
    ) == updated

    assert await upstream_repository.get_current_version() == 4


@pytest.mark.asyncio
async def test_partial_upstream_update(
    upstream_repository,
    service,
):
    """Preserve fields omitted from a partial update."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
        weight=10,
        health_path="/status",
    )

    updated = await upstream_repository.update_upstream(
        upstream.id,
        weight=25,
    )

    assert updated is not None
    assert updated.weight == 25
    assert updated.url == upstream.url
    assert updated.health_path == upstream.health_path
    assert updated.enabled == upstream.enabled


@pytest.mark.asyncio
async def test_disable_and_enable_upstream(
    upstream_repository,
    service,
):
    """Support persistent upstream enable and disable."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    disabled = await upstream_repository.update_upstream(
        upstream.id,
        enabled=False,
    )

    assert disabled is not None
    assert disabled.enabled is False

    enabled = await upstream_repository.update_upstream(
        upstream.id,
        enabled=True,
    )

    assert enabled is not None
    assert enabled.enabled is True

    assert await upstream_repository.get_current_version() == 5


@pytest.mark.asyncio
async def test_update_missing_upstream(upstream_repository):
    """Updating a missing upstream leaves history unchanged."""

    assert await upstream_repository.update_upstream(
        "ups_missing",
        weight=10,
    ) is None

    assert await upstream_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_delete_upstream(
    upstream_repository,
    service,
):
    """Delete an upstream and record the configuration change."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    assert await upstream_repository.delete_upstream(
        upstream.id
    ) is True

    assert await upstream_repository.get_upstream(
        upstream.id
    ) is None

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 4


@pytest.mark.asyncio
async def test_delete_missing_upstream(upstream_repository):
    """Deleting a missing upstream leaves history unchanged."""

    assert await upstream_repository.delete_upstream(
        "ups_missing"
    ) is False

    assert await upstream_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_duplicate_upstream_urls_allowed(
    upstream_repository,
    service,
):
    """Preserve the existing duplicate URL policy."""

    first = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    second = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    assert first.id != second.id
    assert len(await upstream_repository.list_upstreams()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1:8080",
        "http://demo-service-1:8000",
        "http://demo-service-2:8000",
        "https://demo-service-3:8443",
        "http://localhost:1",
        "http://localhost:65535",
    ],
)
async def test_valid_upstream_urls(
    upstream_repository,
    service,
    url,
):
    """Accept valid HTTP and HTTPS allowlisted URLs."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        url,
    )

    assert upstream.url == url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        123,
        "localhost:8080",
        "ftp://localhost",
        "file:///etc/passwd",
        "gopher://localhost",
        "http://",
        "http://unknown-host.example",
        "http://localhost.evil.example",
        "http://169.254.169.254",
        "http://192.168.1.1",
        "http://user:password@localhost",
        "http://user@localhost",
        "http://localhost@unknown-host.example",
        "http://localhost:0",
        "http://localhost:65536",
        "http://localhost:-1",
        "http://localhost:invalid",
        "http://localhost?query=test",
        "http://localhost#fragment",
        "http://localhost/path with spaces",
        "http://local\nhost",
        "http://local\thost",
        "http://localhost/\x00",
        "http://localhost\\path",
        "http://[invalid",
    ],
)
async def test_invalid_upstream_urls(
    upstream_repository,
    service,
    url,
):
    """Reject malformed and non-allowlisted upstream URLs."""

    with pytest.raises(RepositoryValidationError):
        await upstream_repository.create_upstream(
            service.id,
            url,
        )

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "weight",
    [
        1,
        25,
        50,
        100,
    ],
)
async def test_valid_weights(
    upstream_repository,
    service,
    weight,
):
    """Accept supported load-balancing weights."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
        weight=weight,
    )

    assert upstream.weight == weight


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "weight",
    [
        0,
        -1,
        101,
        1000,
        1.5,
        True,
        False,
        "10",
        None,
    ],
)
async def test_invalid_weights(
    upstream_repository,
    service,
    weight,
):
    """Reject invalid load-balancing weights."""

    with pytest.raises(RepositoryValidationError):
        await upstream_repository.create_upstream(
            service.id,
            "http://localhost:8080",
            weight=weight,
        )

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "health_path",
    [
        "/",
        "/health",
        "/ready",
        "/api/v1/status",
        "/health/live",
    ],
)
async def test_valid_health_paths(
    upstream_repository,
    service,
    health_path,
):
    """Accept valid relative health-check paths."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
        health_path=health_path,
    )

    assert upstream.health_path == health_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "health_path",
    [
        "",
        None,
        123,
        "health",
        "http://localhost/health",
        "//unknown-host.example/health",
        "/health?check=true",
        "/health#fragment",
        "/health status",
        "/health\nstatus",
        "/health\tstatus",
        "/health\x00status",
        "/health\\status",
    ],
)
async def test_invalid_health_paths(
    upstream_repository,
    service,
    health_path,
):
    """Reject malformed and host-changing health-check paths."""

    with pytest.raises(RepositoryValidationError):
        await upstream_repository.create_upstream(
            service.id,
            "http://localhost:8080",
            health_path=health_path,
        )

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"url": "ftp://localhost"},
        {"url": "http://unknown-host.example"},
        {"url": "http://localhost:99999"},
        {"weight": 0},
        {"weight": 101},
        {"weight": True},
        {"health_path": "//unknown-host.example"},
        {"health_path": "/health?query=test"},
    ],
)
async def test_invalid_upstream_updates(
    upstream_repository,
    service,
    changes,
):
    """Invalid updates must preserve the original configuration."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    with pytest.raises(RepositoryValidationError):
        await upstream_repository.update_upstream(
            upstream.id,
            **changes,
        )

    assert await upstream_repository.get_upstream(
        upstream.id
    ) == upstream

    assert await upstream_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_allowed_hosts_normalization(
    database,
    service,
):
    """Normalize configured allowlist hostnames."""

    pool, _ = database

    repository = UpstreamRepository(
        pool,
        {" LOCALHOST ", "DEMO-SERVICE-1", ""},
    )

    upstream = await repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    assert upstream.url == "http://localhost:8080"


@pytest.mark.asyncio
async def test_configuration_history(
    upstream_repository,
    service,
    database,
):
    """Record upstream creation, update and deletion history."""

    pool, _ = database

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
        weight=10,
    )

    await upstream_repository.update_upstream(
        upstream.id,
        weight=50,
        enabled=False,
    )

    await upstream_repository.delete_upstream(upstream.id)

    async with pool.acquire() as connection:
        records = await connection.fetch(
            """
            SELECT version, operation, snapshot
            FROM config_versions
            ORDER BY version
            """
        )

    assert [row["version"] for row in records] == [
        1, 2, 3, 4, 5
    ]

    assert [row["operation"] for row in records] == [
        "initial_configuration",
        "create_service",
        "create_upstream",
        "update_upstream",
        "delete_upstream",
    ]

    created = json.loads(records[2]["snapshot"])
    updated = json.loads(records[3]["snapshot"])
    deleted = json.loads(records[4]["snapshot"])

    assert created["upstreams"][upstream.id]["weight"] == 10
    assert updated["upstreams"][upstream.id]["weight"] == 50

    assert updated["upstreams"][upstream.id]["enabled"] is False

    assert deleted["upstreams"] == {}
    assert service.id in deleted["services"]


@pytest.mark.asyncio
async def test_runtime_health_not_persisted(
    upstream_repository,
    service,
    database,
):
    """Runtime health must not appear in persistent snapshots."""

    pool, _ = database

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    async with pool.acquire() as connection:
        snapshot = await connection.fetchval(
            """
            SELECT snapshot
            FROM config_versions
            ORDER BY version DESC
            LIMIT 1
            """
        )

    configuration = json.loads(snapshot)

    assert "healthy" not in configuration["upstreams"][
        upstream.id
    ]

    upstream.healthy = False

    persisted = await upstream_repository.get_upstream(
        upstream.id
    )

    assert persisted is not None
    assert persisted.healthy is True
    assert await upstream_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_creation_rollback(
    upstream_repository,
    service,
    monkeypatch,
):
    """Roll back upstream creation when snapshot recording fails."""

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated upstream snapshot failure")

    monkeypatch.setattr(
        "gatex.db.repositories.upstreams.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated upstream snapshot failure",
    ):
        await upstream_repository.create_upstream(
            service.id,
            "http://localhost:8080",
        )

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_update_rollback(
    upstream_repository,
    service,
    monkeypatch,
):
    """Roll back upstream updates when snapshot recording fails."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
        weight=10,
    )

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated upstream update failure")

    monkeypatch.setattr(
        "gatex.db.repositories.upstreams.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated upstream update failure",
    ):
        await upstream_repository.update_upstream(
            upstream.id,
            weight=100,
            enabled=False,
        )

    assert await upstream_repository.get_upstream(
        upstream.id
    ) == upstream

    assert await upstream_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_deletion_rollback(
    upstream_repository,
    service,
    monkeypatch,
):
    """Roll back upstream deletion when snapshot recording fails."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated upstream deletion failure")

    monkeypatch.setattr(
        "gatex.db.repositories.upstreams.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated upstream deletion failure",
    ):
        await upstream_repository.delete_upstream(upstream.id)

    assert await upstream_repository.get_upstream(
        upstream.id
    ) == upstream

    assert await upstream_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_concurrent_upstream_creation(
    upstream_repository,
    service,
):
    """Persist concurrent upstream writes safely."""

    results = await asyncio.gather(
        *[
            upstream_repository.create_upstream(
                service.id,
                f"http://localhost:{8000 + index}",
                weight=index + 1,
            )
            for index in range(10)
        ]
    )

    assert len(results) == 10
    assert len({upstream.id for upstream in results}) == 10
    assert len(await upstream_repository.list_upstreams()) == 10
    assert await upstream_repository.get_current_version() == 12


@pytest.mark.asyncio
async def test_concurrent_partial_updates(
    upstream_repository,
    service,
):
    """Concurrent partial updates must not overwrite other fields."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    await asyncio.gather(
        upstream_repository.update_upstream(
            upstream.id,
            weight=75,
        ),
        upstream_repository.update_upstream(
            upstream.id,
            health_path="/ready",
        ),
        upstream_repository.update_upstream(
            upstream.id,
            enabled=False,
        ),
    )

    persisted = await upstream_repository.get_upstream(
        upstream.id
    )

    assert persisted is not None
    assert persisted.weight == 75
    assert persisted.health_path == "/ready"
    assert persisted.enabled is False
    assert await upstream_repository.get_current_version() == 6


@pytest.mark.asyncio
async def test_concurrent_deletion(
    upstream_repository,
    service,
):
    """Only one concurrent deletion should succeed."""

    upstream = await upstream_repository.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    results = await asyncio.gather(
        *[
            upstream_repository.delete_upstream(upstream.id)
            for _ in range(5)
        ]
    )

    assert results.count(True) == 1
    assert results.count(False) == 4
    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 4


@pytest.mark.asyncio
async def test_persistence_across_pool_restart(
    database,
    service,
):
    """Upstreams survive database connection pool restarts."""

    pool, _ = database

    repository = UpstreamRepository(
        pool,
        ALLOWED_HOSTS,
    )

    upstream = await repository.create_upstream(
        service.id,
        "http://localhost:8080",
        weight=50,
        health_path="/ready",
    )

    await pool.close()
    await pool.start()

    restarted = UpstreamRepository(
        pool,
        ALLOWED_HOSTS,
    )

    assert await restarted.get_upstream(
        upstream.id
    ) == upstream

    assert await restarted.get_current_version() == 3


@pytest.mark.asyncio
async def test_cascade_on_service_deletion(
    upstream_repository,
    service_repository,
    service,
):
    """Deleting a service removes its persistent upstreams."""

    first = await upstream_repository.create_upstream(
        service.id,
        "http://demo-service-1:8000",
    )

    second = await upstream_repository.create_upstream(
        service.id,
        "http://demo-service-2:8000",
    )

    assert await service_repository.delete_service(
        service.id
    ) is True

    assert await upstream_repository.get_upstream(
        first.id
    ) is None

    assert await upstream_repository.get_upstream(
        second.id
    ) is None

    assert await upstream_repository.list_upstreams() == []
    assert await upstream_repository.get_current_version() == 5


@pytest.mark.asyncio
async def test_unavailable_upstream_repository(
    database,
    service,
):
    """Reject repository operations when the pool is closed."""

    pool, _ = database

    repository = UpstreamRepository(
        pool,
        ALLOWED_HOSTS,
    )

    await pool.close()

    with pytest.raises(RepositoryUnavailableError):
        await repository.list_upstreams()

    with pytest.raises(RepositoryUnavailableError):
        await repository.get_upstream("ups_missing")

    with pytest.raises(RepositoryUnavailableError):
        await repository.create_upstream(
            service.id,
            "http://localhost:8080",
        )

    with pytest.raises(RepositoryUnavailableError):
        await repository.update_upstream(
            "ups_missing",
            weight=10,
        )

    with pytest.raises(RepositoryUnavailableError):
        await repository.delete_upstream("ups_missing")