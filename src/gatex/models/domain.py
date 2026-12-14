"""Core domain entities for GateX configuration and runtime state."""

from dataclasses import dataclass, field
from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Service:
    id: str
    name: str
    description: str = ""
    enabled: bool = True
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class Route:
    id: str
    service_id: str
    path_prefix: str
    methods: list[str] = field(default_factory=lambda: ["GET", "POST", "PATCH", "DELETE"])
    required_scope: str | None = None
    rate_limit_per_minute: int = 100
    timeout_seconds: float = 5.0
    strip_prefix: bool = False
    auth_required: bool = True
    enabled: bool = True


@dataclass
class Upstream:
    id: str
    service_id: str
    url: str
    weight: int = 1
    health_path: str = "/health"
    healthy: bool = True
    enabled: bool = True


@dataclass
class ApiKeyRecord:
    id: str
    name: str
    key_hash: str
    scopes: list[str] = field(default_factory=list)
    expires_at: datetime | None = None
    revoked: bool = False
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class ConfigSnapshot:
    version: int = 1
    services: dict[str, Service] = field(default_factory=dict)
    routes: dict[str, Route] = field(default_factory=dict)
    upstreams: dict[str, Upstream] = field(default_factory=dict)
    api_keys: dict[str, ApiKeyRecord] = field(default_factory=dict)

