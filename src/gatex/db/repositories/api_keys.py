"""Secure asynchronous PostgreSQL repository for gateway API keys."""

from __future__ import annotations

from datetime import datetime, timezone

import asyncpg

from gatex.core.security import (
    generate_api_key,
    hash_api_key,
    verify_api_key,
)
from gatex.db.pool import DatabasePool
from gatex.db.repositories.base import (
    BaseRepository,
    generate_entity_id,
)
from gatex.db.repositories.exceptions import (
    RepositoryValidationError,
)
from gatex.db.repositories.snapshots import (
    record_configuration_version,
)
from gatex.models.domain import ApiKeyRecord


def _to_api_key(record: asyncpg.Record) -> ApiKeyRecord:
    """Convert a database record into an internal API key model."""

    return ApiKeyRecord(
        id=record["id"],
        name=record["name"],
        key_hash=record["key_hash"],
        scopes=list(record["scopes"]),
        expires_at=record["expires_at"],
        revoked=record["revoked"],
        created_at=record["created_at"],
    )


def _validate_name(name: str) -> None:
    """Validate an API key display name."""

    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 100
        or not name.strip()
    ):
        raise RepositoryValidationError(
            "API key name must contain between 1 and 100 characters"
        )

    if any(
        ord(character) < 32 or ord(character) == 127
        for character in name
    ):
        raise RepositoryValidationError(
            "API key name cannot contain control characters"
        )


def _normalize_scopes(
    scopes: list[str] | None,
) -> list[str]:
    """Validate scopes and remove duplicates."""

    if scopes is None:
        return []

    if not isinstance(scopes, list):
        raise RepositoryValidationError(
            "API key scopes must be a list of strings"
        )

    normalized: list[str] = []

    for scope in scopes:
        if not isinstance(scope, str):
            raise RepositoryValidationError(
                "Every API key scope must be a string"
            )

        if not scope:
            raise RepositoryValidationError(
                "API key scopes cannot be empty"
            )

        if any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            for character in scope
        ):
            raise RepositoryValidationError(
                "API key scopes cannot contain whitespace or control characters"
            )

        if scope not in normalized:
            normalized.append(scope)

    return normalized


def _normalize_expiration(
    expires_at: datetime | None,
) -> datetime | None:
    """Normalize expiration timestamps to UTC."""

    if expires_at is None:
        return None

    if not isinstance(expires_at, datetime):
        raise RepositoryValidationError(
            "API key expiration must be a datetime"
        )

    try:
        if expires_at.utcoffset() is None:
            return expires_at.replace(tzinfo=timezone.utc)

        return expires_at.astimezone(timezone.utc)

    except (ValueError, OverflowError) as exc:
        raise RepositoryValidationError(
            "Invalid API key expiration timestamp"
        ) from exc


class ApiKeyRepository(BaseRepository):
    """Persistent API key lifecycle and authentication management."""

    def __init__(
        self,
        pool: DatabasePool,
        key_pepper: str,
    ) -> None:
        super().__init__(pool)

        if (
            not isinstance(key_pepper, str)
            or not key_pepper.strip()
        ):
            raise RepositoryValidationError(
                "API key pepper must be a non-empty string"
            )

        self._key_pepper = key_pepper

    async def create_api_key(
        self,
        name: str,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        """Create an API key and return its raw value exactly once."""

        _validate_name(name)

        normalized_scopes = _normalize_scopes(scopes)

        normalized_expiration = _normalize_expiration(
            expires_at
        )

        raw_key = generate_api_key()

        key_hash = hash_api_key(
            raw_key,
            self._key_pepper,
        )

        key_id = generate_entity_id("key")

        async with self._write_transaction() as connection:
            record = await connection.fetchrow(
                """
                INSERT INTO api_keys (
                    id,
                    name,
                    key_hash,
                    scopes,
                    expires_at,
                    revoked
                )
                VALUES ($1, $2, $3, $4, $5, FALSE)
                RETURNING *
                """,
                key_id,
                name,
                key_hash,
                normalized_scopes,
                normalized_expiration,
            )

            await record_configuration_version(
                connection,
                "create_api_key",
            )

            result = _to_api_key(record)

        return result, raw_key

    async def list_api_keys(
        self,
        include_revoked: bool = True,
    ) -> list[ApiKeyRecord]:
        """List internal API key records."""

        async with self._connection() as connection:
            records = await connection.fetch(
                """
                SELECT *
                FROM api_keys
                WHERE (
                    $1::boolean = TRUE
                    OR revoked = FALSE
                )
                ORDER BY created_at, id
                """,
                include_revoked,
            )

            return [
                _to_api_key(record)
                for record in records
            ]

    async def get_api_key(
        self,
        key_id: str,
    ) -> ApiKeyRecord | None:
        """Retrieve an internal API key record by identifier."""

        async with self._connection() as connection:
            record = await connection.fetchrow(
                """
                SELECT *
                FROM api_keys
                WHERE id = $1
                """,
                key_id,
            )

            if record is None:
                return None

            return _to_api_key(record)

    async def revoke_api_key(
        self,
        key_id: str,
    ) -> bool:
        """Permanently revoke an existing API key."""

        async with self._write_transaction() as connection:
            revoked_id = await connection.fetchval(
                """
                UPDATE api_keys
                SET revoked = TRUE
                WHERE id = $1
                AND revoked = FALSE
                RETURNING id
                """,
                key_id,
            )

            if revoked_id is None:
                return False

            await record_configuration_version(
                connection,
                "revoke_api_key",
            )

            return True

    async def authenticate_key(
        self,
        raw_key: str,
    ) -> ApiKeyRecord | None:
        """Authenticate an active and unexpired API key."""

        if not isinstance(raw_key, str) or not raw_key:
            return None

        if not raw_key.startswith("gx_live_"):
            return None

        if len(raw_key) > 256:
            return None

        if not raw_key.isascii():
            return None

        if any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            for character in raw_key
        ):
            return None

        candidate_hash = hash_api_key(
            raw_key,
            self._key_pepper,
        )

        async with self._connection() as connection:
            record = await connection.fetchrow(
                """
                SELECT *
                FROM api_keys
                WHERE key_hash = $1
                AND revoked = FALSE
                AND (
                    expires_at IS NULL
                    OR expires_at > CURRENT_TIMESTAMP
                )
                """,
                candidate_hash,
            )

            if record is None:
                return None

            if not verify_api_key(
                raw_key,
                record["key_hash"],
                self._key_pepper,
            ):
                return None

            return _to_api_key(record)
        