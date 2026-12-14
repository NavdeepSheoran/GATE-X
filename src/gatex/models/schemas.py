"""Pydantic schemas for Admin Control Plane and Health endpoints."""

from datetime import datetime

from pydantic import BaseModel, Field


class ServiceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = ""
    enabled: bool = True


class ServiceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None
    enabled: bool | None = None


class ServiceResponse(BaseModel):
    id: str
    name: str
    description: str
    enabled: bool
    created_at: datetime


class RouteCreate(BaseModel):
    service_id: str
    path_prefix: str = Field(..., pattern=r"^/.*")
    methods: list[str] = Field(default_factory=lambda: ["GET", "POST", "PATCH", "DELETE"])
    required_scope: str | None = None
    rate_limit_per_minute: int = Field(default=100, ge=1)
    timeout_seconds: float = Field(default=5.0, gt=0)
    strip_prefix: bool = False
    auth_required: bool = True
    enabled: bool = True


class RouteResponse(BaseModel):
    id: str
    service_id: str
    path_prefix: str
    methods: list[str]
    required_scope: str | None
    rate_limit_per_minute: int
    timeout_seconds: float
    strip_prefix: bool
    auth_required: bool
    enabled: bool


class UpstreamCreate(BaseModel):
    service_id: str
    url: str
    weight: int = Field(default=1, ge=1, le=100)
    health_path: str = "/health"
    enabled: bool = True


class UpstreamResponse(BaseModel):
    id: str
    service_id: str
    url: str
    weight: int
    health_path: str
    healthy: bool
    enabled: bool


class ApiKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None


class ApiKeyCreatedResponse(BaseModel):
    id: str
    name: str
    api_key: str
    scopes: list[str]
    expires_at: datetime | None
    created_at: datetime


class HealthResponse(BaseModel):
    status: str
    version: str
    snapshot_version: int
    upstreams_total: int
    upstreams_healthy: int

