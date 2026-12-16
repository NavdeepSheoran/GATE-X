
"""Domain-specific exceptions for persistent configuration repositories."""

from __future__ import annotations


class RepositoryError(Exception):
    """Base exception for repository-level failures."""


class RepositoryValidationError(RepositoryError, ValueError):
    """Raised when repository input fails validation."""


class RepositoryConflictError(RepositoryError, ValueError):
    """Raised when a configuration conflicts with existing data."""


class RepositoryNotFoundError(RepositoryError):
    """Raised when a required configuration entity does not exist."""


class RepositoryIntegrityError(RepositoryError):
    """Raised when persistent configuration integrity is compromised."""


class RepositoryUnavailableError(RepositoryError):
    """Raised when the database cannot be reached or used."""


class ConfigurationVersionError(RepositoryIntegrityError):
    """Raised when configuration version history is invalid."""
