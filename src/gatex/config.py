"""Application configuration and PRD defaults."""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """GateX gateway configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="GATEX_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # Security
    key_pepper: str = "dev-only-change-me-high-entropy-pepper"
    admin_token: str = "dev-admin-token-change-me"
    key_cache_ttl_seconds: int = Field(default=5, ge=1)

    # Traffic & Resilience defaults (from GateX PRD)
    default_rate_limit_per_minute: int = Field(default=100, ge=1)
    upstream_timeout_seconds: float = Field(default=5.0, gt=0)
    health_probe_interval_seconds: float = Field(default=10.0, gt=0)
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_cooldown_seconds: float = Field(default=30.0, gt=0)
    max_request_body_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    max_concurrent_upstream_connections: int = Field(default=200, ge=1)

    # Backing stores
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://gatex:gatex@localhost:5432/gatex"

    # PostgreSQL connection pool configuration
    database_enabled: bool = False
    database_pool_min_size: int = Field(default=2, ge=1)
    database_pool_max_size: int = Field(default=10, ge=1)

    database_connect_timeout: float = Field(
        default=10.0,
        gt=0,
        allow_inf_nan=False,
    )

    database_command_timeout: float = Field(
        default=30.0,
        gt=0,
        allow_inf_nan=False,
    )

    database_acquire_timeout: float = Field(
        default=5.0,
        gt=0,
        allow_inf_nan=False,
    )

    database_close_timeout: float = Field(
        default=10.0,
        gt=0,
        allow_inf_nan=False,
    )

    # Configuration synchronization
    snapshot_refresh_seconds: float = Field(default=5.0, gt=0)

    # Upstream security
    allowed_upstream_hosts: str = (
        "localhost,127.0.0.1,demo-service-1,demo-service-2,demo-service-3"
    )

    @model_validator(mode="after")
    def validate_database_pool(self) -> "Settings":
        """Ensure database pool configuration is valid."""
        if self.database_pool_min_size > self.database_pool_max_size:
            raise ValueError(
                "database_pool_min_size cannot exceed database_pool_max_size"
            )

        return self

    @property
    def allowed_hosts_set(self) -> set[str]:
        """Return normalized set of allowed upstream hostnames."""
        return {
            h.strip().lower()
            for h in self.allowed_upstream_hosts.split(",")
            if h.strip()
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
