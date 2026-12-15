
"""Transactional PostgreSQL schema migrations for GATE-X."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from importlib.resources import files

import asyncpg

from gatex.config import get_settings

logger = logging.getLogger(__name__)

MIGRATION_LOCK_ID = 719482601
MIGRATION_PATTERN = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")

CREATE_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    filename TEXT NOT NULL UNIQUE,
    checksum TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class MigrationError(RuntimeError):
    """Raised when database migration validation fails."""


def discover_migrations() -> list[tuple[int, str, str, str]]:
    """Discover packaged SQL migrations in version order."""
    migration_dir = files("gatex.db.migrations")
    migrations: list[tuple[int, str, str, str]] = []
    seen_versions: set[int] = set()

    for entry in migration_dir.iterdir():
        if not entry.is_file() or not entry.name.endswith(".sql"):
            continue

        match = MIGRATION_PATTERN.fullmatch(entry.name)

        if match is None:
            raise MigrationError(
                f"Invalid migration filename: {entry.name}"
            )

        version = int(match.group(1))

        if version <= 0 or version in seen_versions:
            raise MigrationError(
                f"Invalid or duplicate migration version: {version}"
            )

        sql = entry.read_text(encoding="utf-8")
        sql = sql.replace("\r\n", "\n").replace("\r", "\n")

        if not sql.strip():
            raise MigrationError(
                f"Empty migration file: {entry.name}"
            )

        checksum = hashlib.sha256(
            sql.encode("utf-8")
        ).hexdigest()

        migrations.append(
            (version, entry.name, sql, checksum)
        )
        seen_versions.add(version)

    if not migrations:
        raise MigrationError("No SQL migrations found")

    return sorted(migrations, key=lambda item: item[0])


async def apply_migrations(
    connection: asyncpg.Connection,
) -> list[str]:
    """Apply pending migrations atomically."""
    migrations = discover_migrations()
    applied_names: list[str] = []

    async with connection.transaction():
        await connection.execute(
            "SELECT pg_advisory_xact_lock($1::bigint)",
            MIGRATION_LOCK_ID,
        )

        await connection.execute(CREATE_MIGRATIONS_TABLE)

        rows = await connection.fetch(
            """
            SELECT version, filename, checksum
            FROM schema_migrations
            ORDER BY version
            """
        )

        applied = {row["version"]: row for row in rows}
        available = {item[0]: item for item in migrations}

        for version, record in applied.items():
            migration = available.get(version)

            if migration is None:
                raise MigrationError(
                    f"Applied migration {version} is missing"
                )

            _, filename, _, checksum = migration

            if record["filename"] != filename:
                raise MigrationError(
                    f"Migration filename mismatch: {version}"
                )

            if record["checksum"] != checksum:
                raise MigrationError(
                    f"Migration checksum mismatch: {filename}"
                )

        latest_applied = max(applied, default=0)

        for version, filename, sql, checksum in migrations:
            if version in applied:
                logger.info(
                    "Migration already applied: %s", filename
                )
                continue

            if version < latest_applied:
                raise MigrationError(
                    f"Out-of-order migration: {filename}"
                )

            logger.info("Applying migration: %s", filename)

            await connection.execute(sql)

            await connection.execute(
                """
                INSERT INTO schema_migrations (
                    version,
                    filename,
                    checksum
                )
                VALUES ($1, $2, $3)
                """,
                version,
                filename,
                checksum,
            )

            applied_names.append(filename)

    return applied_names


async def migrate_database(
    database_url: str,
) -> list[str]:
    """Connect to PostgreSQL and apply pending migrations."""
    connection = await asyncpg.connect(
        database_url,
        timeout=10,
        command_timeout=60,
    )

    try:
        return await apply_migrations(connection)
    finally:
        await connection.close()


async def main() -> None:
    """Run migrations from the command line."""
    settings = get_settings()

    applied = await migrate_database(
        settings.database_url
    )

    if applied:
        for filename in applied:
            logger.info(
                "Successfully applied: %s", filename
            )

        logger.info(
            "Applied %d migration(s)", len(applied)
        )
    else:
        logger.info("Database schema is up to date")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    asyncio.run(main())
