"""Admin Control Plane API endpoints."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from gatex import __version__
from gatex.admin.store import ConfigStore
from gatex.models.schemas import (
    ApiKeyCreate,
    ApiKeyCreatedResponse,
    HealthResponse,
    RouteCreate,
    RouteResponse,
    ServiceCreate,
    ServiceResponse,
    ServiceUpdate,
    UpstreamCreate,
    UpstreamResponse,
)


def get_store(request: Request) -> ConfigStore:
    return request.app.state.store


StoreDep = Annotated[ConfigStore, Depends(get_store)]


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> None:
    expected = request.app.state.settings.admin_token
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing admin token",
        )


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.post("/services", response_model=ServiceResponse, status_code=status.HTTP_201_CREATED)
def create_service(payload: ServiceCreate, store: StoreDep) -> ServiceResponse:
    try:
        svc = store.create_service(
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return ServiceResponse(**svc.__dict__)


@router.get("/services", response_model=list[ServiceResponse])
def list_services(store: StoreDep) -> list[ServiceResponse]:
    return [ServiceResponse(**s.__dict__) for s in store.list_services()]


@router.patch("/services/{service_id}", response_model=ServiceResponse)
def update_service(
    service_id: str,
    payload: ServiceUpdate,
    store: StoreDep,
) -> ServiceResponse:
    try:
        svc = store.update_service(
            service_id,
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if svc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")
    return ServiceResponse(**svc.__dict__)


@router.delete("/services/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_service(service_id: str, store: StoreDep) -> None:
    if not store.delete_service(service_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")


@router.post("/routes", response_model=RouteResponse, status_code=status.HTTP_201_CREATED)
def create_route(payload: RouteCreate, store: StoreDep) -> RouteResponse:
    try:
        route = store.create_route(
            service_id=payload.service_id,
            path_prefix=payload.path_prefix,
            methods=payload.methods,
            required_scope=payload.required_scope,
            rate_limit_per_minute=payload.rate_limit_per_minute,
            timeout_seconds=payload.timeout_seconds,
            strip_prefix=payload.strip_prefix,
            auth_required=payload.auth_required,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return RouteResponse(**route.__dict__)


@router.post("/upstreams", response_model=UpstreamResponse, status_code=status.HTTP_201_CREATED)
def create_upstream(
    payload: UpstreamCreate,
    store: StoreDep,
) -> UpstreamResponse:
    try:
        ups = store.create_upstream(
            service_id=payload.service_id,
            url=payload.url,
            weight=payload.weight,
            health_path=payload.health_path,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return UpstreamResponse(**ups.__dict__)


@router.post(
    "/api-keys",
    response_model=ApiKeyCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_api_key(
    payload: ApiKeyCreate,
    store: StoreDep,
) -> ApiKeyCreatedResponse:
    record, raw_key = store.create_api_key(
        name=payload.name,
        scopes=payload.scopes,
        expires_at=payload.expires_at,
    )
    return ApiKeyCreatedResponse(
        id=record.id,
        name=record.name,
        api_key=raw_key,
        scopes=record.scopes,
        expires_at=record.expires_at,
        created_at=record.created_at,
    )


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_api_key(key_id: str, store: StoreDep) -> None:
    if not store.revoke_api_key(key_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")


@router.get("/health", response_model=HealthResponse)
def admin_health(store: StoreDep) -> HealthResponse:
    snap = store.snapshot()
    upstreams = list(snap.upstreams.values())
    healthy_count = sum(1 for u in upstreams if u.enabled and u.healthy)
    return HealthResponse(
        status="ok",
        version=__version__,
        snapshot_version=snap.version,
        upstreams_total=len(upstreams),
        upstreams_healthy=healthy_count,
    )

