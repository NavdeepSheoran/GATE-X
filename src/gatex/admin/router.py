"""Admin Control Plane API endpoints."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status

from gatex import __version__
from gatex.admin.backend import (
    ConfigurationBackend,
    InMemoryConfigurationBackend,
)
from gatex.admin.errors import admin_error_boundary
from gatex.admin.runtime import RuntimeConfigurationStore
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


def get_store(
    request: Request,
) -> ConfigStore | RuntimeConfigurationStore:
    """Return the active runtime configuration store."""
    return request.app.state.store


def get_backend(request: Request) -> ConfigurationBackend:
    """Resolve the administrative backend without allowing stale bindings."""

    store = get_store(request)

    backend = getattr(
        request.app.state,
        "configuration_backend",
        None,
    )

    database_enabled = request.app.state.settings.database_enabled

    if isinstance(backend, InMemoryConfigurationBackend):
        if database_enabled or not isinstance(store, ConfigStore) or not backend.is_bound_to(store):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Configuration backend is unavailable",
            )

        return backend

    if backend is not None:
        return backend

    if not database_enabled and isinstance(store, ConfigStore):
        return InMemoryConfigurationBackend(store)

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Configuration backend is unavailable",
    )


StoreDep = Annotated[
    ConfigStore | RuntimeConfigurationStore,
    Depends(get_store),
]

BackendDep = Annotated[
    ConfigurationBackend,
    Depends(get_backend),
]


def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> None:
    """Authenticate administrative requests without ambiguous credentials."""

    expected = request.app.state.settings.admin_token
    supplied_tokens = request.headers.getlist("x-admin-token")

    if (
        len(supplied_tokens) != 1
        or not x_admin_token
        or not expected
        or not hmac.compare_digest(
            x_admin_token.encode("utf-8"),
            expected.encode("utf-8"),
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing admin token",
        )


router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


@router.post(
    "/services",
    response_model=ServiceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_service(
    payload: ServiceCreate,
    backend: BackendDep,
) -> ServiceResponse:
    """Create a service using the configured backend."""

    with admin_error_boundary(
        "create_service",
        conflict_status=status.HTTP_409_CONFLICT,
        validation_status=status.HTTP_409_CONFLICT,
    ):
        svc = await backend.create_service(
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
        )

        return ServiceResponse(**svc.__dict__)


@router.get(
    "/services",
    response_model=list[ServiceResponse],
)
async def list_services(
    backend: BackendDep,
) -> list[ServiceResponse]:
    """List configured services."""

    with admin_error_boundary(
        "list_services",
        write=False,
    ):
        services = await backend.list_services()

        return [ServiceResponse(**service.__dict__) for service in services]


@router.patch(
    "/services/{service_id}",
    response_model=ServiceResponse,
)
async def update_service(
    service_id: str,
    payload: ServiceUpdate,
    backend: BackendDep,
) -> ServiceResponse:
    """Update an existing service."""

    with admin_error_boundary(
        "update_service",
        conflict_status=status.HTTP_409_CONFLICT,
        validation_status=status.HTTP_409_CONFLICT,
    ):
        svc = await backend.update_service(
            service_id=service_id,
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
        )

        if svc is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Service not found",
            )

        return ServiceResponse(**svc.__dict__)


@router.delete(
    "/services/{service_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_service(
    service_id: str,
    backend: BackendDep,
) -> None:
    """Delete a service and its dependent configuration."""

    with admin_error_boundary("delete_service"):
        if not await backend.delete_service(service_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Service not found",
            )


@router.post(
    "/routes",
    response_model=RouteResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_route(
    payload: RouteCreate,
    backend: BackendDep,
) -> RouteResponse:
    """Create a gateway route."""

    with admin_error_boundary(
        "create_route",
        not_found_status=status.HTTP_400_BAD_REQUEST,
    ):
        route = await backend.create_route(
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

        return RouteResponse(**route.__dict__)


@router.post(
    "/upstreams",
    response_model=UpstreamResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_upstream(
    payload: UpstreamCreate,
    backend: BackendDep,
    store: StoreDep,
) -> UpstreamResponse:
    """Create an upstream using the active backend."""

    with admin_error_boundary(
        "create_upstream",
        not_found_status=status.HTTP_400_BAD_REQUEST,
    ):
        upstream = await backend.create_upstream(
            service_id=payload.service_id,
            url=payload.url,
            weight=payload.weight,
            health_path=payload.health_path,
            enabled=payload.enabled,
        )

        if isinstance(store, RuntimeConfigurationStore):
            snapshot = store.snapshot()
            published = snapshot.upstreams.get(upstream.id)

            if published is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Upstream configuration is unavailable",
                )

            upstream = published

        return UpstreamResponse(**upstream.__dict__)


@router.post(
    "/api-keys",
    response_model=ApiKeyCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_api_key(
    payload: ApiKeyCreate,
    backend: BackendDep,
    response: Response,
) -> ApiKeyCreatedResponse:
    """Create an API key and return its raw value only once."""

    with admin_error_boundary("create_api_key"):
        record, raw_key = await backend.create_api_key(
            name=payload.name,
            scopes=payload.scopes,
            expires_at=payload.expires_at,
        )

        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"

        return ApiKeyCreatedResponse(
            id=record.id,
            name=record.name,
            api_key=raw_key,
            scopes=record.scopes,
            expires_at=record.expires_at,
            created_at=record.created_at,
        )


@router.delete(
    "/api-keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_api_key(
    key_id: str,
    backend: BackendDep,
) -> None:
    """Revoke an existing API key."""

    with admin_error_boundary("revoke_api_key"):
        if not await backend.revoke_api_key(key_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="API key not found",
            )


@router.get(
    "/health",
    response_model=HealthResponse,
)
async def admin_health(
    store: StoreDep,
) -> HealthResponse:
    """Report the currently published configuration health."""

    with admin_error_boundary(
        "admin_health",
        write=False,
    ):
        snapshot = store.snapshot()

        upstreams = list(snapshot.upstreams.values())

        healthy_count = sum(1 for upstream in upstreams if upstream.enabled and upstream.healthy)

        return HealthResponse(
            status="ok",
            version=__version__,
            snapshot_version=snapshot.version,
            upstreams_total=len(upstreams),
            upstreams_healthy=healthy_count,
        )
