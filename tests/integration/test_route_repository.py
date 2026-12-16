"""PostgreSQL integration tests for persistent route repositories."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as pytestmark  # noqa: E402

from gatex.db.repositories import (  # noqa: E402
    RepositoryConflictError,
    RepositoryNotFoundError,
    RepositoryUnavailableError,
    RepositoryValidationError,
    RouteRepository,
    ServiceRepository,
)

# Register the shared database fixture without shadowing its import.
database = database_fixture


@pytest_asyncio.fixture
async def route_repository(database):  # noqa: F811
    """Provide an isolated route repository."""
    pool, _ = database
    return RouteRepository(pool)


@pytest_asyncio.fixture
async def service_repository(database):  # noqa: F811
    """Provide an isolated service repository."""
    pool, _ = database
    return ServiceRepository(pool)


@pytest_asyncio.fixture
async def service(service_repository):
    """Create a service for route integration tests."""
    return await service_repository.create_service(
        "route-test-service"
    )


@pytest.mark.asyncio
async def test_initial_routes(route_repository):
    """A new configuration contains no routes."""

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_create_route(route_repository, service):
    """Create and retrieve a persistent route."""

    route = await route_repository.create_route(
        service_id=service.id,
        path_prefix="/users",
        methods=["GET", "POST"],
    )

    assert route.id.startswith("rte_")
    assert route.service_id == service.id
    assert route.path_prefix == "/users"
    assert route.methods == ["GET", "POST"]
    assert route.required_scope is None
    assert route.rate_limit_per_minute == 100
    assert route.timeout_seconds == 5.0
    assert route.strip_prefix is False
    assert route.auth_required is True
    assert route.enabled is True

    persisted = await route_repository.get_route(route.id)

    assert persisted == route
    assert await route_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_create_custom_route(route_repository, service):
    """Persist all custom route configuration fields."""

    route = await route_repository.create_route(
        service_id=service.id,
        path_prefix="/payments",
        methods=["POST"],
        required_scope="payments:write",
        rate_limit_per_minute=250,
        timeout_seconds=12.5,
        strip_prefix=True,
        auth_required=False,
        enabled=False,
    )

    persisted = await route_repository.get_route(route.id)

    assert persisted == route
    assert persisted.required_scope == "payments:write"
    assert persisted.rate_limit_per_minute == 250
    assert persisted.timeout_seconds == 12.5
    assert persisted.strip_prefix is True
    assert persisted.auth_required is False
    assert persisted.enabled is False


@pytest.mark.asyncio
async def test_normalize_route_prefix(route_repository, service):
    """Remove trailing slashes from route prefixes."""

    route = await route_repository.create_route(
        service.id,
        "/users///",
        ["GET"],
    )

    assert route.path_prefix == "/users"


@pytest.mark.asyncio
async def test_root_route(route_repository, service):
    """Preserve the root route prefix."""

    route = await route_repository.create_route(
        service.id,
        "/",
        ["GET"],
    )

    assert route.path_prefix == "/"


@pytest.mark.asyncio
async def test_normalize_http_methods(route_repository, service):
    """Normalize method casing and remove duplicates."""

    route = await route_repository.create_route(
        service.id,
        "/methods",
        ["get", "POST", "GET", " patch "],
    )

    assert route.methods == ["GET", "POST", "PATCH"]


@pytest.mark.asyncio
async def test_normalize_any_method(route_repository, service):
    """Canonicalize wildcard route methods."""

    route = await route_repository.create_route(
        service.id,
        "/wildcard",
        ["GET", "any", "POST"],
    )

    assert route.methods == ["ANY"]


@pytest.mark.asyncio
async def test_missing_service(route_repository):
    """Reject routes referencing nonexistent services."""

    with pytest.raises(RepositoryNotFoundError):
        await route_repository.create_route(
            "svc_missing",
            "/users",
            ["GET"],
        )

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_get_missing_route(route_repository):
    """Unknown route identifiers return None."""

    assert await route_repository.get_route("rte_missing") is None


@pytest.mark.asyncio
async def test_list_routes(route_repository, service):
    """Return all persisted routes."""

    first = await route_repository.create_route(
        service.id,
        "/users",
        ["GET"],
    )

    second = await route_repository.create_route(
        service.id,
        "/products",
        ["GET"],
    )

    routes = await route_repository.list_routes()

    assert len(routes) == 2
    assert {route.id for route in routes} == {
        first.id,
        second.id,
    }


@pytest.mark.asyncio
async def test_list_routes_by_service(
    route_repository,
    service_repository,
    service,
):
    """Filter routes by their associated service."""

    second_service = await service_repository.create_service(
        "second-service"
    )

    first = await route_repository.create_route(
        service.id,
        "/first",
        ["GET"],
    )

    second = await route_repository.create_route(
        second_service.id,
        "/second",
        ["GET"],
    )

    assert await route_repository.list_routes(service.id) == [
        first
    ]

    assert await route_repository.list_routes(
        second_service.id
    ) == [second]

    assert await route_repository.list_routes(
        "svc_missing"
    ) == []


@pytest.mark.asyncio
async def test_delete_route(route_repository, service):
    """Delete a route and increment configuration history."""

    route = await route_repository.create_route(
        service.id,
        "/delete",
        ["GET"],
    )

    assert await route_repository.delete_route(route.id) is True
    assert await route_repository.get_route(route.id) is None
    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 4


@pytest.mark.asyncio
async def test_delete_missing_route(route_repository):
    """Deleting a missing route leaves history unchanged."""

    assert await route_repository.delete_route(
        "rte_missing"
    ) is False

    assert await route_repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_duplicate_route(route_repository, service):
    """Reject identical enabled routes."""

    original = await route_repository.create_route(
        service.id,
        "/users",
        ["GET"],
    )

    with pytest.raises(RepositoryConflictError):
        await route_repository.create_route(
            service.id,
            "/users",
            ["GET"],
        )

    assert await route_repository.list_routes() == [original]
    assert await route_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_normalized_prefix_conflict(
    route_repository,
    service,
):
    """Trailing slashes cannot bypass conflict detection."""

    await route_repository.create_route(
        service.id,
        "/users",
        ["GET"],
    )

    with pytest.raises(RepositoryConflictError):
        await route_repository.create_route(
            service.id,
            "/users/",
            ["get"],
        )


@pytest.mark.asyncio
async def test_overlapping_methods_conflict(
    route_repository,
    service,
):
    """Reject partially overlapping method sets."""

    await route_repository.create_route(
        service.id,
        "/users",
        ["GET", "POST"],
    )

    with pytest.raises(RepositoryConflictError):
        await route_repository.create_route(
            service.id,
            "/users",
            ["POST", "PATCH"],
        )


@pytest.mark.asyncio
async def test_disjoint_methods_allowed(
    route_repository,
    service,
):
    """Allow distinct methods on the same path."""

    first = await route_repository.create_route(
        service.id,
        "/users",
        ["GET"],
    )

    second = await route_repository.create_route(
        service.id,
        "/users",
        ["POST"],
    )

    assert first.id != second.id
    assert len(await route_repository.list_routes()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_methods", "new_methods"),
    [
        (["ANY"], ["GET"]),
        (["GET"], ["ANY"]),
        (["ANY"], ["ANY"]),
    ],
)
async def test_wildcard_conflicts(
    route_repository,
    service,
    existing_methods,
    new_methods,
):
    """Wildcard methods conflict with all enabled methods."""

    await route_repository.create_route(
        service.id,
        "/wildcard",
        existing_methods,
    )

    with pytest.raises(RepositoryConflictError):
        await route_repository.create_route(
            service.id,
            "/wildcard",
            new_methods,
        )

    assert len(await route_repository.list_routes()) == 1


@pytest.mark.asyncio
async def test_nested_prefixes_allowed(
    route_repository,
    service,
):
    """Allow nested prefixes for longest-prefix routing."""

    await route_repository.create_route(
        service.id,
        "/users",
        ["GET"],
    )

    await route_repository.create_route(
        service.id,
        "/users/profile",
        ["GET"],
    )

    assert len(await route_repository.list_routes()) == 2


@pytest.mark.asyncio
async def test_cross_service_route_conflict(
    route_repository,
    service_repository,
    service,
):
    """Route conflicts apply across different services."""

    second_service = await service_repository.create_service(
        "another-service"
    )

    await route_repository.create_route(
        service.id,
        "/shared",
        ["GET"],
    )

    with pytest.raises(RepositoryConflictError):
        await route_repository.create_route(
            second_service.id,
            "/shared",
            ["GET"],
        )


@pytest.mark.asyncio
async def test_disabled_existing_route(
    route_repository,
    service,
):
    """Disabled existing routes do not block new routes."""

    disabled = await route_repository.create_route(
        service.id,
        "/disabled",
        ["GET"],
        enabled=False,
    )

    enabled = await route_repository.create_route(
        service.id,
        "/disabled",
        ["GET"],
    )

    assert disabled.enabled is False
    assert enabled.enabled is True
    assert len(await route_repository.list_routes()) == 2


@pytest.mark.asyncio
async def test_disabled_new_route_conflict(
    route_repository,
    service,
):
    """Preserve conflict behaviour for disabled new routes."""

    await route_repository.create_route(
        service.id,
        "/users",
        ["GET"],
    )

    with pytest.raises(RepositoryConflictError):
        await route_repository.create_route(
            service.id,
            "/users",
            ["GET"],
            enabled=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "users",
        "https://example.com",
        "/users?name=test",
        "/users#fragment",
        "/invalid path",
        "/invalid\npath",
        "/invalid\tpath",
        "/invalid\x00path",
        None,
    ],
)
async def test_invalid_prefixes(
    route_repository,
    service,
    prefix,
):
    """Reject malformed route prefixes."""

    with pytest.raises(RepositoryValidationError):
        await route_repository.create_route(
            service.id,
            prefix,
            ["GET"],
        )

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "methods",
    [
        [],
        [""],
        [" "],
        ["GET POST"],
        ["GET/POST"],
        ["GET\nPOST"],
        [123],
        None,
        "GET",
    ],
)
async def test_invalid_http_methods(
    route_repository,
    service,
    methods,
):
    """Reject invalid HTTP method configurations."""

    with pytest.raises(RepositoryValidationError):
        await route_repository.create_route(
            service.id,
            "/invalid-method",
            methods,
        )

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rate_limit",
    [
        0,
        -1,
        2147483648,
        1.5,
        True,
        "100",
    ],
)
async def test_invalid_rate_limits(
    route_repository,
    service,
    rate_limit,
):
    """Reject invalid rate-limit values."""

    with pytest.raises(RepositoryValidationError):
        await route_repository.create_route(
            service.id,
            "/invalid-rate",
            ["GET"],
            rate_limit_per_minute=rate_limit,
        )

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeout",
    [
        0,
        -1,
        float("inf"),
        float("-inf"),
        float("nan"),
        True,
        "5",
    ],
)
async def test_invalid_timeouts(
    route_repository,
    service,
    timeout,
):
    """Reject invalid and non-finite timeout values."""

    with pytest.raises(RepositoryValidationError):
        await route_repository.create_route(
            service.id,
            "/invalid-timeout",
            ["GET"],
            timeout_seconds=timeout,
        )

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_route_configuration_history(
    route_repository,
    service,
    database,  # noqa: F811
):
    """Persist route creation and deletion snapshots."""

    pool, _ = database

    route = await route_repository.create_route(
        service.id,
        "/history",
        ["GET"],
        required_scope="history:read",
    )

    await route_repository.delete_route(route.id)

    async with pool.acquire() as connection:
        records = await connection.fetch(
            """
            SELECT version, operation, snapshot
            FROM config_versions
            ORDER BY version
            """
        )

    assert [row["version"] for row in records] == [
        1, 2, 3, 4
    ]

    assert [row["operation"] for row in records] == [
        "initial_configuration",
        "create_service",
        "create_route",
        "delete_route",
    ]

    created = json.loads(records[2]["snapshot"])
    deleted = json.loads(records[3]["snapshot"])

    assert created["version"] == 3
    assert created["routes"][route.id]["path_prefix"] == (
        "/history"
    )
    assert created["routes"][route.id]["required_scope"] == (
        "history:read"
    )

    assert deleted["version"] == 4
    assert deleted["routes"] == {}
    assert service.id in deleted["services"]


@pytest.mark.asyncio
async def test_route_creation_rollback(
    route_repository,
    service,
    monkeypatch,
):
    """Roll back route creation when versioning fails."""

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated route snapshot failure")

    monkeypatch.setattr(
        "gatex.db.repositories.routes.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated route snapshot failure",
    ):
        await route_repository.create_route(
            service.id,
            "/rollback",
            ["GET"],
        )

    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_route_deletion_rollback(
    route_repository,
    service,
    monkeypatch,
):
    """Restore a deleted route when versioning fails."""

    route = await route_repository.create_route(
        service.id,
        "/rollback-delete",
        ["GET"],
    )

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated deletion snapshot failure")

    monkeypatch.setattr(
        "gatex.db.repositories.routes.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated deletion snapshot failure",
    ):
        await route_repository.delete_route(route.id)

    assert await route_repository.get_route(route.id) == route
    assert await route_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_concurrent_route_creation(
    route_repository,
    service,
):
    """Concurrent non-conflicting routes persist successfully."""

    results = await asyncio.gather(
        *[
            route_repository.create_route(
                service.id,
                f"/concurrent/{index}",
                ["GET"],
            )
            for index in range(10)
        ]
    )

    assert len(results) == 10
    assert len({route.id for route in results}) == 10
    assert len(await route_repository.list_routes()) == 10
    assert await route_repository.get_current_version() == 12


@pytest.mark.asyncio
async def test_concurrent_route_conflicts(
    route_repository,
    service,
):
    """Only one concurrent conflicting route can be created."""

    results = await asyncio.gather(
        *[
            route_repository.create_route(
                service.id,
                "/concurrent-conflict",
                ["GET"],
            )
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
    assert len(await route_repository.list_routes()) == 1
    assert await route_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_concurrent_wildcard_conflicts(
    route_repository,
    service,
):
    """Concurrent wildcard registration cannot bypass locking."""

    results = await asyncio.gather(
        route_repository.create_route(
            service.id,
            "/concurrent-wildcard",
            ["GET"],
        ),
        route_repository.create_route(
            service.id,
            "/concurrent-wildcard",
            ["ANY"],
        ),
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
    assert len(conflicts) == 1
    assert await route_repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_route_persistence_across_pool_restart(
    database,  # noqa: F811
    service,
):
    """Routes survive connection pool restarts."""

    pool, _ = database

    repository = RouteRepository(pool)

    route = await repository.create_route(
        service.id,
        "/persistent",
        ["GET"],
    )

    await pool.close()
    await pool.start()

    restarted = RouteRepository(pool)

    assert await restarted.get_route(route.id) == route
    assert await restarted.get_current_version() == 3


@pytest.mark.asyncio
async def test_route_cascade_on_service_deletion(
    route_repository,
    service_repository,
    service,
):
    """Deleting a service removes its persistent routes."""

    route = await route_repository.create_route(
        service.id,
        "/cascade",
        ["GET"],
    )

    assert await service_repository.delete_service(
        service.id
    ) is True

    assert await route_repository.get_route(route.id) is None
    assert await route_repository.list_routes() == []
    assert await route_repository.get_current_version() == 4


@pytest.mark.asyncio
async def test_unavailable_route_repository(
    database,  # noqa: F811
    service,
):
    """Reject operations when the database pool is closed."""

    pool, _ = database
    repository = RouteRepository(pool)

    await pool.close()

    with pytest.raises(RepositoryUnavailableError):
        await repository.list_routes()

    with pytest.raises(RepositoryUnavailableError):
        await repository.create_route(
            service.id,
            "/unavailable",
            ["GET"],
        )