"""Configuration snapshot serialization and transactional version history."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import asyncpg

from gatex.db.repositories.base import BaseRepository


def _json_default(value: Any) -> str:
    """Serialize supported non-native JSON values."""
    if isinstance(value, datetime):
        return value.isoformat()

    raise TypeError(f"Unsupported snapshot value: {type(value).__name__}")


def _serialize_record(
    record: asyncpg.Record,
) -> dict[str, Any]:
    """Convert a persistent record into a JSON-compatible snapshot record."""

    return {
        field: (value.isoformat() if isinstance(value, datetime) else value)
        for field, value in record.items()
    }


async def build_configuration_snapshot(
    connection: asyncpg.Connection,
    version: int,
) -> dict[str, Any]:
    """Build a JSON-compatible configuration snapshot from persistent records.

    Public and historical snapshots share the same representation.
    Credential hashes and transient runtime health are excluded.
    """

    services = await connection.fetch(
        """
        SELECT id, name, description, enabled, created_at
        FROM services
        ORDER BY id
        """
    )

    routes = await connection.fetch(
        """
        SELECT
            id,
            service_id,
            path_prefix,
            methods,
            required_scope,
            rate_limit_per_minute,
            timeout_seconds,
            strip_prefix,
            auth_required,
            enabled
        FROM routes
        ORDER BY id
        """
    )

    upstreams = await connection.fetch(
        """
        SELECT
            id,
            service_id,
            url,
            weight,
            health_path,
            enabled
        FROM upstreams
        ORDER BY id
        """
    )

    api_keys = await connection.fetch(
        """
        SELECT
            id,
            name,
            scopes,
            expires_at,
            revoked,
            created_at
        FROM api_keys
        ORDER BY id
        """
    )

    return {
        "version": version,
        "services": {row["id"]: _serialize_record(row) for row in services},
        "routes": {row["id"]: _serialize_record(row) for row in routes},
        "upstreams": {row["id"]: _serialize_record(row) for row in upstreams},
        "api_keys": {row["id"]: _serialize_record(row) for row in api_keys},
    }


async def record_configuration_version(
    connection: asyncpg.Connection,
    operation: str,
) -> int:
    """Record a new configuration version inside a locked transaction."""

    if not connection.is_in_transaction():
        raise RuntimeError("Configuration versioning requires an active transaction")

    current_version = await BaseRepository._current_version(connection)

    next_version = current_version + 1

    snapshot = await build_configuration_snapshot(
        connection,
        next_version,
    )

    serialized_snapshot = json.dumps(
        snapshot,
        default=_json_default,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )

    await connection.execute(
        """
        INSERT INTO config_versions (
            version,
            snapshot,
            operation
        )
        VALUES ($1, $2::jsonb, $3)
        """,
        next_version,
        serialized_snapshot,
        operation,
    )

    return next_version
