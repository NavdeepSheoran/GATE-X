"""PostgreSQL integration tests for persistent API key management."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg")

from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as pytestmark  # noqa: E402

from gatex.core.security import hash_api_key  # noqa: E402
from gatex.db.repositories import (  # noqa: E402
    ApiKeyRepository,
    RepositoryConflictError,
    RepositoryUnavailableError,
    RepositoryValidationError,
)

database = database_fixture

TEST_PEPPER = "integration-test-pepper"


@pytest_asyncio.fixture
async def repository(database):
    """Provide an isolated API key repository."""
    pool, _ = database
    return ApiKeyRepository(pool, TEST_PEPPER)


@pytest.mark.asyncio
async def test_initial_api_keys(repository):
    assert await repository.list_api_keys() == []
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_create_api_key(repository):
    record, raw_key = await repository.create_api_key(
        "Test API Key"
    )

    assert record.id.startswith("key_")
    assert raw_key.startswith("gx_live_")
    assert len(raw_key) == 51
    assert record.name == "Test API Key"
    assert record.key_hash != raw_key
    assert len(record.key_hash) == 64
    assert record.key_hash == hash_api_key(
        raw_key, TEST_PEPPER
    )
    assert record.scopes == []
    assert record.expires_at is None
    assert record.revoked is False
    assert record.created_at.tzinfo is not None

    assert await repository.get_api_key(record.id) == record
    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_create_key_with_scopes(repository):
    record, _ = await repository.create_api_key(
        "Scoped Key",
        scopes=["users:read", "users:write"],
    )

    assert record.scopes == [
        "users:read",
        "users:write",
    ]


@pytest.mark.asyncio
async def test_scope_deduplication(repository):
    record, _ = await repository.create_api_key(
        "Duplicate Scopes",
        scopes=[
            "users:read",
            "users:write",
            "users:read",
        ],
    )

    assert record.scopes == [
        "users:read",
        "users:write",
    ]


@pytest.mark.asyncio
async def test_scope_case_sensitivity(repository):
    record, _ = await repository.create_api_key(
        "Case Sensitive",
        scopes=["READ", "read"],
    )

    assert record.scopes == ["READ", "read"]


@pytest.mark.asyncio
async def test_empty_scopes(repository):
    record, _ = await repository.create_api_key(
        "Empty Scopes",
        scopes=[],
    )

    assert record.scopes == []


@pytest.mark.asyncio
async def test_unique_api_keys(repository):
    first, first_raw = await repository.create_api_key(
        "First Key"
    )

    second, second_raw = await repository.create_api_key(
        "Second Key"
    )

    assert first.id != second.id
    assert first_raw != second_raw
    assert first.key_hash != second.key_hash


@pytest.mark.asyncio
async def test_duplicate_names_allowed(repository):
    first, _ = await repository.create_api_key(
        "Same Name"
    )

    second, _ = await repository.create_api_key(
        "Same Name"
    )

    assert first.id != second.id
    assert first.name == second.name
    assert len(await repository.list_api_keys()) == 2


@pytest.mark.asyncio
async def test_get_missing_api_key(repository):
    assert await repository.get_api_key(
        "key_missing"
    ) is None


@pytest.mark.asyncio
async def test_list_api_keys(repository):
    first, _ = await repository.create_api_key("First")
    second, _ = await repository.create_api_key("Second")

    records = await repository.list_api_keys()

    assert len(records) == 2
    assert {record.id for record in records} == {
        first.id,
        second.id,
    }


@pytest.mark.asyncio
async def test_list_excluding_revoked_keys(repository):
    first, _ = await repository.create_api_key("First")
    second, _ = await repository.create_api_key("Second")

    await repository.revoke_api_key(first.id)

    records = await repository.list_api_keys(
        include_revoked=False
    )

    assert len(records) == 1
    assert records[0].id == second.id

    assert len(
        await repository.list_api_keys(
            include_revoked=True
        )
    ) == 2


@pytest.mark.asyncio
async def test_authenticate_valid_key(repository):
    record, raw_key = await repository.create_api_key(
        "Authentication Key",
        scopes=["users:read"],
    )

    authenticated = await repository.authenticate_key(
        raw_key
    )

    assert authenticated == record
    assert authenticated.scopes == ["users:read"]

    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_authenticate_unknown_key(repository):
    assert await repository.authenticate_key(
        "gx_live_unknown_key"
    ) is None


@pytest.mark.asyncio
async def test_authenticate_modified_key(repository):
    _, raw_key = await repository.create_api_key(
        "Original Key"
    )

    modified_key = raw_key + "modified"

    assert await repository.authenticate_key(
        modified_key
    ) is None


@pytest.mark.asyncio
async def test_hash_cannot_authenticate(repository):
    record, _ = await repository.create_api_key(
        "Hash Test"
    )

    assert await repository.authenticate_key(
        record.key_hash
    ) is None


@pytest.mark.asyncio
async def test_wrong_pepper_rejected(database, repository):
    pool, _ = database

    _, raw_key = await repository.create_api_key(
        "Pepper Test"
    )

    wrong_repository = ApiKeyRepository(
        pool,
        "different-test-pepper",
    )

    assert await wrong_repository.authenticate_key(
        raw_key
    ) is None

    assert await repository.authenticate_key(
        raw_key
    ) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_key",
    [
        "",
        None,
        123,
        b"gx_live_test",
        "invalid-prefix",
        "GX_LIVE_test",
        "gx_live_" + "a" * 300,
        "gx_live_test key",
        "gx_live_test\nkey",
        "gx_live_test\tkey",
        "gx_live_test\x00key",
        "gx_live_test\x7fkey",
        "gx_live_\u00e9",
    ],
)
async def test_invalid_credentials(repository, raw_key):
    assert await repository.authenticate_key(
        raw_key
    ) is None

    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_constant_time_verification_failure(
    repository,
    monkeypatch,
):
    _, raw_key = await repository.create_api_key(
        "Verification Test"
    )

    monkeypatch.setattr(
        "gatex.db.repositories.api_keys.verify_api_key",
        lambda *args: False,
    )

    assert await repository.authenticate_key(
        raw_key
    ) is None


@pytest.mark.asyncio
async def test_future_expiration(repository):
    expiration = datetime.now(timezone.utc) + timedelta(
        days=30
    )

    record, raw_key = await repository.create_api_key(
        "Future Expiration",
        expires_at=expiration,
    )

    assert record.expires_at == expiration

    assert await repository.authenticate_key(
        raw_key
    ) == record


@pytest.mark.asyncio
async def test_expired_key_rejected(repository):
    expiration = datetime.now(timezone.utc) - timedelta(
        days=1
    )

    record, raw_key = await repository.create_api_key(
        "Expired Key",
        expires_at=expiration,
    )

    assert record.expires_at == expiration

    assert await repository.authenticate_key(
        raw_key
    ) is None


@pytest.mark.asyncio
async def test_naive_expiration_normalized(repository):
    expiration = datetime(2099, 1, 1, 12, 0)

    record, _ = await repository.create_api_key(
        "Naive Expiration",
        expires_at=expiration,
    )

    assert record.expires_at == expiration.replace(
        tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_timezone_expiration_normalized(repository):
    offset = timezone(timedelta(hours=5, minutes=30))

    expiration = datetime(
        2099, 1, 1, 12, 0,
        tzinfo=offset,
    )

    record, _ = await repository.create_api_key(
        "Timezone Test",
        expires_at=expiration,
    )

    assert record.expires_at == expiration.astimezone(
        timezone.utc
    )

    assert record.expires_at.utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_expiration_after_creation(
    repository,
    database,
):
    pool, _ = database

    record, raw_key = await repository.create_api_key(
        "Expiration Transition"
    )

    assert await repository.authenticate_key(
        raw_key
    ) is not None

    # Test-only mutation to avoid timing-dependent sleeps.
    async with pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE api_keys
            SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second'
            WHERE id = $1
            """,
            record.id,
        )

    assert await repository.authenticate_key(
        raw_key
    ) is None


@pytest.mark.asyncio
async def test_revoke_api_key(repository):
    record, raw_key = await repository.create_api_key(
        "Revocation Test"
    )

    assert await repository.authenticate_key(
        raw_key
    ) is not None

    assert await repository.revoke_api_key(
        record.id
    ) is True

    persisted = await repository.get_api_key(record.id)

    assert persisted is not None
    assert persisted.revoked is True

    assert await repository.authenticate_key(
        raw_key
    ) is None

    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_repeated_revocation(repository):
    record, _ = await repository.create_api_key(
        "Repeated Revocation"
    )

    assert await repository.revoke_api_key(
        record.id
    ) is True

    assert await repository.revoke_api_key(
        record.id
    ) is False

    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_revoke_missing_key(repository):
    assert await repository.revoke_api_key(
        "key_missing"
    ) is False

    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_revocation_visible_across_repositories(
    database,
    repository,
):
    pool, _ = database

    second_repository = ApiKeyRepository(
        pool,
        TEST_PEPPER,
    )

    record, raw_key = await repository.create_api_key(
        "Shared Revocation"
    )

    assert await second_repository.authenticate_key(
        raw_key
    ) is not None

    await repository.revoke_api_key(record.id)

    assert await second_repository.authenticate_key(
        raw_key
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        "   ",
        "x" * 101,
        None,
        123,
        "invalid\nname",
        "invalid\tname",
        "invalid\x00name",
        "invalid\x7fname",
    ],
)
async def test_invalid_key_names(repository, name):
    with pytest.raises(RepositoryValidationError):
        await repository.create_api_key(name)

    assert await repository.list_api_keys() == []
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "A",
        "x" * 100,
        "Production API Key",
        "Development Key 01",
    ],
)
async def test_valid_key_names(repository, name):
    record, _ = await repository.create_api_key(name)

    assert record.name == name


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scopes",
    [
        "users:read",
        ("users:read",),
        {"users:read"},
        [None],
        [123],
        [""],
        [" "],
        ["users read"],
        ["users\nread"],
        ["users\tread"],
        ["users\x00read"],
        ["users\x7fread"],
    ],
)
async def test_invalid_scopes(repository, scopes):
    with pytest.raises(RepositoryValidationError):
        await repository.create_api_key(
            "Invalid Scopes",
            scopes=scopes,
        )

    assert await repository.list_api_keys() == []
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expiration",
    [
        "2099-01-01",
        123,
        True,
        [],
        {},
    ],
)
async def test_invalid_expiration(repository, expiration):
    with pytest.raises(RepositoryValidationError):
        await repository.create_api_key(
            "Invalid Expiration",
            expires_at=expiration,
        )

    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_expiration_overflow(repository):
    expiration = datetime.min.replace(
        tzinfo=timezone(timedelta(hours=1))
    )

    with pytest.raises(RepositoryValidationError):
        await repository.create_api_key(
            "Overflow Expiration",
            expires_at=expiration,
        )

    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pepper",
    [
        "",
        " ",
        "   ",
        None,
        123,
    ],
)
async def test_invalid_pepper(database, pepper):
    pool, _ = database

    with pytest.raises(RepositoryValidationError):
        ApiKeyRepository(pool, pepper)


@pytest.mark.asyncio
async def test_raw_key_not_stored(
    repository,
    database,
):
    pool, _ = database

    record, raw_key = await repository.create_api_key(
        "Storage Security"
    )

    async with pool.acquire() as connection:
        stored = await connection.fetchrow(
            """
            SELECT *
            FROM api_keys
            WHERE id = $1
            """,
            record.id,
        )

    assert stored is not None

    stored_values = dict(stored)

    assert "raw_key" not in stored_values
    assert "api_key" not in stored_values
    assert raw_key not in str(stored_values)
    assert TEST_PEPPER not in str(stored_values)

    assert stored_values["key_hash"] == hash_api_key(
        raw_key,
        TEST_PEPPER,
    )


@pytest.mark.asyncio
async def test_configuration_history(
    repository,
    database,
):
    pool, _ = database

    record, raw_key = await repository.create_api_key(
        "History Test",
        scopes=["users:read"],
    )

    await repository.revoke_api_key(record.id)

    async with pool.acquire() as connection:
        records = await connection.fetch(
            """
            SELECT version, operation, snapshot
            FROM config_versions
            ORDER BY version
            """
        )

    assert [row["version"] for row in records] == [
        1, 2, 3
    ]

    assert [row["operation"] for row in records] == [
        "initial_configuration",
        "create_api_key",
        "revoke_api_key",
    ]

    created = json.loads(records[1]["snapshot"])
    revoked = json.loads(records[2]["snapshot"])

    assert created["api_keys"][record.id]["revoked"] is False
    assert revoked["api_keys"][record.id]["revoked"] is True

    assert created["api_keys"][record.id]["scopes"] == [
        "users:read"
    ]

    for row in records:
        snapshot = row["snapshot"]
        configuration = json.loads(snapshot)

        assert raw_key not in snapshot
        assert record.key_hash not in snapshot
        assert TEST_PEPPER not in snapshot

        for key in configuration["api_keys"].values():
            assert "key_hash" not in key
            assert "raw_key" not in key
            assert "api_key" not in key
            assert "pepper" not in key


@pytest.mark.asyncio
async def test_duplicate_hash_rollback(
    repository,
    monkeypatch,
):
    _, raw_key = await repository.create_api_key(
        "Original Key"
    )

    monkeypatch.setattr(
        "gatex.db.repositories.api_keys.generate_api_key",
        lambda: raw_key,
    )

    with pytest.raises(RepositoryConflictError):
        await repository.create_api_key(
            "Duplicate Credential"
        )

    assert len(await repository.list_api_keys()) == 1
    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_creation_rollback(
    repository,
    monkeypatch,
):
    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated key creation failure")

    monkeypatch.setattr(
        "gatex.db.repositories.api_keys.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated key creation failure",
    ):
        await repository.create_api_key("Rollback Key")

    assert await repository.list_api_keys() == []
    assert await repository.get_current_version() == 1


@pytest.mark.asyncio
async def test_revocation_rollback(
    repository,
    monkeypatch,
):
    record, raw_key = await repository.create_api_key(
        "Revocation Rollback"
    )

    async def fail_versioning(connection, operation):
        raise RuntimeError("Simulated revocation failure")

    monkeypatch.setattr(
        "gatex.db.repositories.api_keys.record_configuration_version",
        fail_versioning,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated revocation failure",
    ):
        await repository.revoke_api_key(record.id)

    persisted = await repository.get_api_key(record.id)

    assert persisted is not None
    assert persisted.revoked is False

    assert await repository.authenticate_key(
        raw_key
    ) is not None

    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_concurrent_key_creation(
    repository,
    database,
):
    pool, _ = database

    results = await asyncio.gather(
        *[
            repository.create_api_key(
                f"Concurrent Key {index}"
            )
            for index in range(10)
        ]
    )

    assert len(results) == 10

    assert len({
        record.id for record, _ in results
    }) == 10

    assert len({
        raw_key for _, raw_key in results
    }) == 10

    assert len({
        record.key_hash for record, _ in results
    }) == 10

    assert len(await repository.list_api_keys()) == 10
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
async def test_concurrent_revocation(repository):
    record, raw_key = await repository.create_api_key(
        "Concurrent Revocation"
    )

    results = await asyncio.gather(
        *[
            repository.revoke_api_key(record.id)
            for _ in range(5)
        ]
    )

    assert results.count(True) == 1
    assert results.count(False) == 4

    assert await repository.authenticate_key(
        raw_key
    ) is None

    assert await repository.get_current_version() == 3


@pytest.mark.asyncio
async def test_concurrent_authentication(repository):
    record, raw_key = await repository.create_api_key(
        "Concurrent Authentication"
    )

    results = await asyncio.gather(
        *[
            repository.authenticate_key(raw_key)
            for _ in range(10)
        ]
    )

    assert all(result == record for result in results)

    assert await repository.get_current_version() == 2


@pytest.mark.asyncio
async def test_persistence_across_pool_restart(
    repository,
    database,
):
    pool, _ = database

    record, raw_key = await repository.create_api_key(
        "Persistent Key",
        scopes=["users:read"],
    )

    await pool.close()
    await pool.start()

    restarted = ApiKeyRepository(
        pool,
        TEST_PEPPER,
    )

    assert await restarted.get_api_key(
        record.id
    ) == record

    assert await restarted.authenticate_key(
        raw_key
    ) == record

    assert await restarted.get_current_version() == 2


@pytest.mark.asyncio
async def test_revocation_survives_pool_restart(
    repository,
    database,
):
    pool, _ = database

    record, raw_key = await repository.create_api_key(
        "Persistent Revocation"
    )

    await repository.revoke_api_key(record.id)

    await pool.close()
    await pool.start()

    restarted = ApiKeyRepository(
        pool,
        TEST_PEPPER,
    )

    persisted = await restarted.get_api_key(record.id)

    assert persisted is not None
    assert persisted.revoked is True

    assert await restarted.authenticate_key(
        raw_key
    ) is None

    assert await restarted.get_current_version() == 3


@pytest.mark.asyncio
async def test_unavailable_repository(
    repository,
    database,
):
    pool, _ = database

    record, raw_key = await repository.create_api_key(
        "Unavailable Repository"
    )

    await pool.close()

    with pytest.raises(RepositoryUnavailableError):
        await repository.list_api_keys()

    with pytest.raises(RepositoryUnavailableError):
        await repository.get_api_key(record.id)

    with pytest.raises(RepositoryUnavailableError):
        await repository.create_api_key("Another Key")

    with pytest.raises(RepositoryUnavailableError):
        await repository.revoke_api_key(record.id)

    with pytest.raises(RepositoryUnavailableError):
        await repository.authenticate_key(raw_key)