"""Persistent configuration repositories for GATE-X."""

from importlib import import_module
from typing import Any

from gatex.db.repositories.exceptions import (
    ConfigurationVersionError,
    RepositoryConflictError,
    RepositoryError,
    RepositoryIntegrityError,
    RepositoryNotFoundError,
    RepositoryUnavailableError,
    RepositoryValidationError,
)

_LAZY_EXPORTS = {
    "ApiKeyRepository": "api_keys",
    "BaseRepository": "base",
    "ConfigurationRepository": "configuration",
    "RouteRepository": "routes",
    "ServiceRepository": "services",
    "UpstreamRepository": "upstreams",
}

__all__ = [
    "ApiKeyRepository",
    "BaseRepository",
    "ConfigurationRepository",
    "ConfigurationVersionError",
    "RepositoryConflictError",
    "RepositoryError",
    "RepositoryIntegrityError",
    "RepositoryNotFoundError",
    "RepositoryUnavailableError",
    "RepositoryValidationError",
    "RouteRepository",
    "ServiceRepository",
    "UpstreamRepository",
]


def __getattr__(name: str) -> Any:
    """Load PostgreSQL-dependent repositories only when requested."""

    module_name = _LAZY_EXPORTS.get(name)

    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    module = import_module(f"{__name__}.{module_name}")

    value = getattr(module, name)

    globals()[name] = value

    return value


def __dir__() -> list[str]:
    """Expose lazy repository exports during introspection."""
    return sorted(set(globals()) | set(__all__))
