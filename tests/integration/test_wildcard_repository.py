"""PostgreSQL integration tests for wildcard route consistency."""

import asyncio
import json

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as pytestmark  # noqa: E402

from gatex.db.repositories import (  # noqa: E402
    RepositoryConflictError,
    RouteRepository,
    ServiceRepository,
)

database = database_fixture


@pytest_asyncio.fixture
async def repository(database):  # noqa: F811
    pool, _ = database
    return RouteRepository(pool)


@pytest_asyncio.fixture
async def service(database):  # noqa: F811
    pool, _ = database
    return await ServiceRepository(pool).create_service(
        "wildcard-integration-service"
    )


# --- Wildcard normalization ---


@pytest.mark.parametrize(
    "methods",
    [
        ["*"],
        ["ANY"],
        ["any"],
        [" * "],
        [" any "],
        ["GET", "*"],
        ["POST", "ANY"],
        ["GET", "*", "ANY", "POST"],
    ],
)
async def test_persistent_wildcard_normalization(
    repository,
    service,
    methods,
):
    route = await repository.create_route(
        service.id,
        "/api/wildcard",
        methods,
    )

    assert route.methods == ["ANY"]

    persisted = await repository.get_route(route.id)

    assert persisted is not None
    assert persisted.methods == ["ANY"]
    assert await repository.get_current_version() == 3


# --- Conflict detection ---


@pytest.mark.parametrize(
    ("existing_methods", "new_methods"),
    [
        (["ANY"], ["GET"]),
        (["*"], ["GET"]),
        (["GET"], ["ANY"]),
        (["GET"], ["*"]),
        (["ANY"], ["ANY"]),
        (["ANY"], ["*"]),
        (["*"], ["ANY"]),
        (["*"], ["*"]),
        (["any"], ["POST"]),
        (["POST"], ["any"]),
        (["GET", "*"], ["DELETE"]),
        (["PATCH"], ["POST", "*"]),
    ],
)
async def test_persistent_wildcard_conflicts(
    repository,
    service,
    existing_methods,
    new_methods,
):
    original = await repository.create_route(
        service.id,
        "/api/wildcard",
        existing_methods,
    )

    version = await repository.get_current_version()

    with pytest.raises(RepositoryConflictError):
        await repository.create_route(
            service.id,
            "/api/wildcard",
            new_methods,
        )

    assert await repository.list_routes() == [original]
    assert await repository.get_current_version() == version


# --- Legacy database compatibility ---


@pytest.mark.parametrize(
    "legacy_methods",
    [
        ["*"],
        ["ANY"],
        ["GET", "*"],
        ["POST", "*"],
    ],
)
async def test_legacy_wildcard_conflicts(
    database,  # noqa: F811
    repository,
    service,
    legacy_methods,
):
    pool, _ = database

    original = await repository.create_route(
        service.id,
        "/api/legacy",
        ["GET"],
    )

    # Test-only modification simulating a legacy database record.
    async with pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE routes
            SET methods = $1::text[]
            WHERE id = $2
            """,
            legacy_methods,
            original.id,
        )

    version = await repository.get_current_version()

    with pytest.raises(RepositoryConflictError):
        await repository.create_route(
            service.id,
            "/api/legacy",
            ["DELETE"],
        )

    assert len(await repository.list_routes()) == 1
    assert await repository.get_current_version() == version


# --- Disabled route behavior ---


@pytest.mark.parametrize("wildcard", ["ANY", "*"])
async def test_disabled_wildcard_allows_new_route(
    repository,
    service,
    wildcard,
):
    disabled = await repository.create_route(
        service.id,
        "/api/disabled",
        [wildcard],
        enabled=False,
    )

    enabled = await repository.create_route(
        service.id,
        "/api/disabled",
        ["GET"],
    )

    assert disabled.enabled is False
    assert enabled.enabled is True
    assert len(await repository.list_routes()) == 2


@pytest.mark.parametrize("wildcard", ["ANY", "*"])
async def test_enabled_wildcard_blocks_disabled_route(
    repository,
    service,
    wildcard,
):
    await repository.create_route(
        service.id,
        "/api/disabled",
        [wildcard],
    )

    with pytest.raises(RepositoryConflictError):
        await repository.create_route(
            service.id,
            "/api/disabled",
            ["GET"],
            enabled=False,
        )

    assert len(await repository.list_routes()) == 1


# --- Prefix normalization ---


@pytest.mark.parametrize("wildcard", ["ANY", "*"])
async def test_trailing_slash_wildcard_conflict(
    repository,
    service,
    wildcard,
):
    await repository.create_route(
        service.id,
        "/api/users///",
        [wildcard],
    )

    with pytest.raises(RepositoryConflictError):
        await repository.create_route(
            service.id,
            "/api/users",
            ["POST"],
        )


async def test_nested_wildcard_routes_allowed(
    repository,
    service,
):
    parent = await repository.create_route(
        service.id,
        "/api",
        ["*"],
    )

    child = await repository.create_route(
        service.id,
        "/api/users",
        ["ANY"],
    )

    assert parent.id != child.id
    assert parent.methods == ["ANY"]
    assert child.methods == ["ANY"]
    assert len(await repository.list_routes()) == 2


# --- Cross-service conflicts ---


@pytest.mark.parametrize("wildcard", ["ANY", "*"])
async def test_cross_service_wildcard_conflict(
    database,  # noqa: F811
    repository,
    service,
    wildcard,
):
    pool, _ = database

    other_service = await ServiceRepository(pool).create_service(
        "second-wildcard-service"
    )

    await repository.create_route(
        service.id,
        "/api/shared",
        [wildcard],
    )

    version = await repository.get_current_version()

    with pytest.raises(RepositoryConflictError):
        await repository.create_route(
            other_service.id,
            "/api/shared",
            ["POST"],
        )

    assert await repository.get_current_version() == version
    assert len(await repository.list_routes()) == 1


# --- Concurrent wildcard registration ---


@pytest.mark.parametrize(
    ("first_methods", "second_methods"),
    [
        (["GET"], ["*"]),
        (["*"], ["POST"]),
        (["ANY"], ["*"]),
        (["*"], ["*"]),
        (["GET", "*"], ["DELETE"]),
    ],
)
async def test_concurrent_wildcard_registration(
    repository,
    service,
    first_methods,
    second_methods,
):
    results = await asyncio.gather(
        repository.create_route(
            service.id,
            "/api/concurrent",
            first_methods,
        ),
        repository.create_route(
            service.id,
            "/api/concurrent",
            second_methods,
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
    assert len(await repository.list_routes()) == 1
    assert await repository.get_current_version() == 3


async def test_multiple_concurrent_wildcards(
    repository,
    service,
):
    results = await asyncio.gather(
        *[
            repository.create_route(
                service.id,
                "/api/concurrent-wildcards",
                ["*"] if index % 2 == 0 else ["ANY"],
            )
            for index in range(10)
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
    assert len(conflicts) == 9
    assert len(await repository.list_routes()) == 1
    assert await repository.get_current_version() == 3


# --- Configuration history integrity ---


@pytest.mark.parametrize("wildcard", ["ANY", "*"])
async def test_wildcard_configuration_history(
    database,  # noqa: F811
    repository,
    service,
    wildcard,
):
    pool, _ = database

    route = await repository.create_route(
        service.id,
        "/api/history",
        [wildcard],
    )

    async with pool.acquire() as connection:
        record = await connection.fetchrow(
            """
            SELECT version, operation, snapshot
            FROM config_versions
            ORDER BY version DESC
            LIMIT 1
            """
        )

    assert record is not None
    assert record["version"] == 3
    assert record["operation"] == "create_route"

    snapshot = json.loads(record["snapshot"])

    assert snapshot["routes"][route.id]["methods"] == ["ANY"]

    with pytest.raises(RepositoryConflictError):
        await repository.create_route(
            service.id,
            "/api/history",
            ["GET"],
        )

    assert await repository.get_current_version() == 3


# --- Persistence across connection pool restart ---


async def test_wildcard_survives_pool_restart(
    database,  # noqa: F811
    repository,
    service,
):
    pool, _ = database

    route = await repository.create_route(
        service.id,
        "/api/persistent",
        ["*"],
    )

    await pool.close()
    await pool.start()

    restarted = RouteRepository(pool)

    persisted = await restarted.get_route(route.id)

    assert persisted is not None
    assert persisted.methods == ["ANY"]

    with pytest.raises(RepositoryConflictError):
        await restarted.create_route(
            service.id,
            "/api/persistent",
            ["POST"],
        )

    assert await restarted.get_current_version() == 3