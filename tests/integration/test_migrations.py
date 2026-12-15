
"""Integration tests for PostgreSQL schema migrations."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio

asyncpg = pytest.importorskip("asyncpg")

from gatex.db import migrate  # noqa: E402

TEST_DATABASE_URL = os.getenv("GATEX_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="GATEX_TEST_DATABASE_URL is not configured",
)

EXPECTED_TABLES = {
    "services",
    "routes",
    "upstreams",
    "api_keys",
    "config_versions",
    "schema_migrations",
}


@pytest_asyncio.fixture
async def database():
    """Create an isolated schema for each integration test."""
    connection = await asyncpg.connect(
        TEST_DATABASE_URL,
        timeout=10,
        command_timeout=60,
    )

    schema = f"test_{uuid4().hex}"
    created = False

    try:
        database_name = await connection.fetchval(
            "SELECT current_database()"
        )

        if database_name != "gatex_test":
            raise RuntimeError(
                "Migration tests must use the gatex_test database"
            )

        await connection.execute(f'CREATE SCHEMA "{schema}"')
        created = True

        await connection.execute(
            f'SET search_path TO "{schema}"'
        )

        yield connection, schema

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


@pytest.mark.asyncio
async def test_initial_migration(database):
    """The initial migration creates all required tables."""
    connection, schema = database

    applied = await migrate.apply_migrations(connection)

    assert "001_initial.sql" in applied

    rows = await connection.fetch(
        """
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = $1
        """,
        schema,
    )

    tables = {row["tablename"] for row in rows}

    assert EXPECTED_TABLES.issubset(tables)

    version = await connection.fetchval(
        "SELECT MAX(version) FROM config_versions"
    )

    assert version == 1


@pytest.mark.asyncio
async def test_migration_idempotency(database):
    """Repeated migrations do not create duplicate records."""
    connection, _ = database

    first = await migrate.apply_migrations(connection)
    second = await migrate.apply_migrations(connection)

    assert first
    assert second == []

    count = await connection.fetchval(
        "SELECT COUNT(*) FROM schema_migrations"
    )

    assert count == len(migrate.discover_migrations())

    versions = await connection.fetchval(
        "SELECT COUNT(*) FROM config_versions"
    )

    assert versions == 1


@pytest.mark.asyncio
async def test_checksum_mismatch(database):
    """Modified migration checksums are rejected."""
    connection, _ = database

    await migrate.apply_migrations(connection)

    await connection.execute(
        """
        UPDATE schema_migrations
        SET checksum = 'invalid_checksum'
        WHERE version = 1
        """
    )

    with pytest.raises(
        migrate.MigrationError,
        match="checksum mismatch",
    ):
        await migrate.apply_migrations(connection)


@pytest.mark.asyncio
async def test_transactional_rollback(database, monkeypatch):
    """Failed migrations leave no partially created tables."""
    connection, schema = database

    migrations = migrate.discover_migrations()

    broken_migration = (
        999,
        "999_broken.sql",
        """
        CREATE TABLE rollback_probe (id INTEGER);
        SELECT * FROM nonexistent_table;
        """,
        "test_checksum",
    )

    monkeypatch.setattr(
        migrate,
        "discover_migrations",
        lambda: [*migrations, broken_migration],
    )

    with pytest.raises(asyncpg.UndefinedTableError):
        await migrate.apply_migrations(connection)

    count = await connection.fetchval(
        """
        SELECT COUNT(*)
        FROM pg_tables
        WHERE schemaname = $1
        """,
        schema,
    )

    assert count == 0


@pytest.mark.asyncio
async def test_concurrent_migrations(database):
    """Concurrent migration runners apply each migration once."""
    connection, schema = database

    second_connection = await asyncpg.connect(
        TEST_DATABASE_URL,
        timeout=10,
        command_timeout=60,
    )

    try:
        await second_connection.execute(
            f'SET search_path TO "{schema}"'
        )

        results = await asyncio.gather(
            migrate.apply_migrations(connection),
            migrate.apply_migrations(second_connection),
        )

        expected_count = len(migrate.discover_migrations())

        assert sum(len(result) for result in results) == expected_count
        assert any(result == [] for result in results)

        count = await connection.fetchval(
            "SELECT COUNT(*) FROM schema_migrations"
        )

        assert count == expected_count

    finally:
        await second_connection.close()


@pytest.mark.asyncio
async def test_service_cascade_deletion(database):
    """Deleting a service removes its routes and upstreams."""
    connection, _ = database

    await migrate.apply_migrations(connection)

    await connection.execute(
        """
        INSERT INTO services (id, name)
        VALUES ('svc_test', 'test-service')
        """
    )

    await connection.execute(
        """
        INSERT INTO routes (id, service_id, path_prefix)
        VALUES ('rte_test', 'svc_test', '/test')
        """
    )

    await connection.execute(
        """
        INSERT INTO upstreams (id, service_id, url)
        VALUES (
            'ups_test',
            'svc_test',
            'http://localhost:8080'
        )
        """
    )

    await connection.execute(
        "DELETE FROM services WHERE id = 'svc_test'"
    )

    routes = await connection.fetchval(
        "SELECT COUNT(*) FROM routes"
    )

    upstreams = await connection.fetchval(
        "SELECT COUNT(*) FROM upstreams"
    )

    assert routes == 0
    assert upstreams == 0
