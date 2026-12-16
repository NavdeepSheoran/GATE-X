"""GateX FastAPI application entrypoint."""

import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from gatex import __version__
from gatex.admin.backend import InMemoryConfigurationBackend
from gatex.admin.manager import (
    ConfigurationManager,
    ConfigurationUnavailableError,
    PersistentConfigurationBackend,
)
from gatex.admin.request_context import RequestConfiguration
from gatex.admin.router import router as admin_router
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.admin.store import ConfigStore
from gatex.config import Settings, get_settings
from gatex.core.exceptions import (
    ForbiddenError,
    GatewayError,
    PayloadTooLargeError,
    RouteNotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from gatex.core.logging import configure_logging, get_logger, request_id_ctx
from gatex.models.schemas import HealthResponse
from gatex.observability.metrics import (
    CIRCUIT_TRIPS,
    QUOTA_REJECTIONS,
    REQUEST_COUNT,
    REQUEST_LATENCY,
    render_metrics,
)
from gatex.proxy.client import ProxyClient
from gatex.resilience.circuit_breaker import CircuitBreakerRegistry
from gatex.resilience.health_checker import HealthChecker
from gatex.resilience.rate_limiter import RedisFixedWindowLimiter
from gatex.routing.balancer import WeightedRoundRobinBalancer
from gatex.routing.matcher import match_route

logger = get_logger("gateway")


def _extract_api_key(request: Request) -> str | None:
    api_key = request.headers.get("x-api-key")

    if api_key:
        return api_key.strip()

    auth = request.headers.get("authorization")

    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip()

    return None


def create_app(
    settings: Settings | None = None,
    redis_client: Redis | None = None,
    http_client: httpx.AsyncClient | None = None,
    enable_health_probes: bool = True,
) -> FastAPI:
    """Application factory for GateX gateway."""

    cfg = settings or get_settings()

    configure_logging(cfg.log_level)

    store: ConfigStore | RuntimeConfigurationStore

    if cfg.database_enabled:
        store = RuntimeConfigurationStore(
            key_pepper=cfg.key_pepper,
        )

        memory_backend = None

    else:
        store = ConfigStore(
            key_pepper=cfg.key_pepper,
            allowed_hosts=cfg.allowed_hosts_set,
            key_cache_ttl_seconds=cfg.key_cache_ttl_seconds,
        )

        memory_backend = InMemoryConfigurationBackend(store)

    balancer = WeightedRoundRobinBalancer()

    circuit_breakers = CircuitBreakerRegistry(
        failure_threshold=cfg.circuit_failure_threshold,
        cooldown_seconds=cfg.circuit_cooldown_seconds,
    )

    rate_limiter = RedisFixedWindowLimiter(
        redis_client=redis_client,
        window_seconds=60,
    )

    owns_http_client = http_client is None
    owns_redis = redis_client is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            app.state.database_pool = None
            app.state.configuration_repository = None
            app.state.configuration_manager = None

            if cfg.database_enabled:
                from gatex.db.pool import create_database_pool
                from gatex.db.repositories import ConfigurationRepository

                if not isinstance(store, RuntimeConfigurationStore):
                    raise RuntimeError("Persistent configuration requires a runtime store")

                store.mark_unavailable()

                app.state.configuration_backend = None

                database_pool = create_database_pool(cfg)

                stack.push_async_callback(database_pool.close)

                await database_pool.start()

                if not await database_pool.health_check():
                    raise RuntimeError("PostgreSQL startup health check failed")

                app.state.database_pool = database_pool

                stack.callback(
                    setattr,
                    app.state,
                    "database_pool",
                    None,
                )

                repository = ConfigurationRepository(
                    pool=database_pool,
                    key_pepper=cfg.key_pepper,
                    allowed_hosts=cfg.allowed_hosts_set,
                )

                manager = ConfigurationManager(
                    repository=repository,
                    publisher=store,
                )

                stack.push_async_callback(manager.shutdown)

                await manager.initialize()

                backend = PersistentConfigurationBackend(
                    repository=repository,
                    manager=manager,
                )

                app.state.configuration_repository = repository
                app.state.configuration_manager = manager
                app.state.configuration_backend = backend

                stack.callback(
                    setattr,
                    app.state,
                    "configuration_repository",
                    None,
                )

                stack.callback(
                    setattr,
                    app.state,
                    "configuration_manager",
                    None,
                )

                stack.callback(
                    setattr,
                    app.state,
                    "configuration_backend",
                    None,
                )

            client = http_client or httpx.AsyncClient(
                follow_redirects=False,
                limits=httpx.Limits(
                    max_connections=cfg.max_concurrent_upstream_connections,
                    max_keepalive_connections=50,
                ),
            )

            if owns_http_client:
                stack.push_async_callback(client.aclose)

            app.state.http_client = client
            app.state.proxy = ProxyClient(client)

            if owns_redis and cfg.redis_url:
                try:
                    app.state.redis = Redis.from_url(
                        cfg.redis_url,
                        decode_responses=False,
                    )

                    stack.push_async_callback(app.state.redis.aclose)

                    rate_limiter.set_client(app.state.redis)

                except Exception:
                    app.state.redis = None
                    rate_limiter.set_client(None)

            else:
                app.state.redis = redis_client
                rate_limiter.set_client(redis_client)

            stack.callback(
                rate_limiter.set_client,
                redis_client,
            )

            stack.callback(
                setattr,
                app.state,
                "redis",
                redis_client,
            )

            health_checker = HealthChecker(
                store=store,
                client=client,
                interval_seconds=cfg.health_probe_interval_seconds,
            )

            app.state.health_checker = health_checker

            stack.callback(
                setattr,
                app.state,
                "health_checker",
                None,
            )

            stack.push_async_callback(health_checker.stop)

            if enable_health_probes:
                health_checker.start()

            yield

    app = FastAPI(
        title="GateX API Gateway",
        version=__version__,
        lifespan=lifespan,
    )

    app.state.database_pool = None
    app.state.configuration_repository = None
    app.state.configuration_manager = None
    app.state.configuration_backend = memory_backend

    app.state.settings = cfg
    app.state.store = store
    app.state.balancer = balancer
    app.state.circuit_breakers = circuit_breakers
    app.state.rate_limiter = rate_limiter
    app.state.redis = redis_client
    app.state.health_checker = None

    if http_client is not None:
        app.state.http_client = http_client
        app.state.proxy = ProxyClient(http_client)

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(
        _: Request,
        exc: GatewayError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": exc.error_code,
                "detail": exc.detail,
            },
            headers=exc.headers,
        )

    app.include_router(admin_router)

    @app.get(
        "/health",
        response_model=HealthResponse,
        tags=["internal"],
    )
    def health(request: Request) -> HealthResponse:
        try:
            snap = request.app.state.store.snapshot()

        except ConfigurationUnavailableError:
            raise ServiceUnavailableError() from None

        upstreams = list(snap.upstreams.values())

        return HealthResponse(
            status="ok",
            version=__version__,
            snapshot_version=snap.version,
            upstreams_total=len(upstreams),
            upstreams_healthy=sum(1 for u in upstreams if u.enabled and u.healthy),
        )

    @app.get("/metrics", tags=["internal"])
    def metrics() -> Response:
        payload, content_type = render_metrics()

        return Response(
            content=payload,
            media_type=content_type,
        )

    @app.api_route(
        "/api/{path:path}",
        methods=[
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
            "HEAD",
            "OPTIONS",
        ],
        tags=["proxy"],
    )
    async def proxy_api(
        request: Request,
        path: str,
    ) -> Response:
        start = time.perf_counter()

        req_id = request.headers.get("x-request-id") or uuid.uuid4().hex

        token = request_id_ctx.set(req_id)

        route_id = "unmatched"
        upstream_id = "none"
        status_code = 500
        reservation = None

        try:
            configuration = RequestConfiguration.capture(request.app.state.store)

            full_path = f"/api/{path}" if path else "/api"

            route = match_route(
                configuration.snapshot,
                request.method,
                full_path,
            )

            if route is None:
                raise RouteNotFoundError()

            route_id = route.id

            # Authentication and scope validation.
            key_id = "anonymous"
            raw_key: str | None = None

            if route.auth_required:
                raw_key = _extract_api_key(request)

                if not raw_key:
                    raise UnauthorizedError()

                key_record = configuration.authenticate_key(raw_key)

                if key_record is None:
                    raise UnauthorizedError()

                key_id = key_record.id

                if route.required_scope and route.required_scope not in key_record.scopes:
                    raise ForbiddenError(f"Missing required scope: {route.required_scope}")

            # Atomic Redis rate limiting with fail-closed behavior.
            try:
                remaining, reset_sec = await rate_limiter.check_and_increment(
                    key_id=key_id,
                    route_id=route.id,
                    limit=route.rate_limit_per_minute,
                )

            except GatewayError as rl_err:
                if rl_err.status_code == 429:
                    QUOTA_REJECTIONS.labels(route_id=route.id).inc()

                raise

            # Bound request size.
            body = await request.body()

            if len(body) > cfg.max_request_body_bytes:
                raise PayloadTooLargeError()

            # Reject configuration changes during asynchronous processing.
            configuration.ensure_current()

            # Recheck persistent credentials after asynchronous operations.
            if configuration.is_persistent and route.auth_required:
                if raw_key is None:
                    raise UnauthorizedError()

                current_key = configuration.authenticate_key(raw_key)

                if current_key is None or current_key.id != key_id:
                    raise UnauthorizedError()

                if route.required_scope and route.required_scope not in current_key.scopes:
                    raise ForbiddenError(f"Missing required scope: {route.required_scope}")

            # Select a healthy upstream with an available circuit.
            healthy_upstreams = configuration.get_healthy_upstreams(route.service_id)

            eligible = [u for u in healthy_upstreams if circuit_breakers.can_attempt(u.id)]

            selected = None

            while eligible:
                candidate = balancer.select(
                    route.service_id,
                    eligible,
                )

                if candidate is None:
                    break

                configuration.ensure_current()

                reservation = circuit_breakers.reserve_request(candidate.id)

                if reservation is not None:
                    selected = candidate
                    break

                eligible = [u for u in eligible if u.id != candidate.id]

            if selected is None or reservation is None:
                raise ServiceUnavailableError()

            upstream_id = selected.id

            # Construct the upstream target path.
            forward_path = full_path

            if route.strip_prefix and full_path.startswith(route.path_prefix):
                forward_path = full_path[len(route.path_prefix) :] or "/"

                if not forward_path.startswith("/"):
                    forward_path = "/" + forward_path

            target_url = f"{selected.url.rstrip('/')}{forward_path}"

            client_host = request.client.host if request.client else None

            # Configuration failures must not count as upstream failures.
            try:
                configuration.ensure_current()

            except BaseException:
                circuit_breakers.release_reservation(reservation)
                raise

            try:
                resp_status, resp_headers, resp_body = await request.app.state.proxy.forward(
                    method=request.method,
                    target_url=target_url,
                    query_string=request.url.query,
                    headers=dict(request.headers),
                    body=body,
                    timeout_seconds=route.timeout_seconds,
                    request_id=req_id,
                    client_host=client_host,
                )

            except GatewayError:
                if circuit_breakers.complete_failure(reservation):
                    CIRCUIT_TRIPS.labels(upstream_id=selected.id).inc()

                raise

            except BaseException:
                circuit_breakers.release_reservation(reservation)
                raise

            if resp_status >= 500:
                if circuit_breakers.complete_failure(reservation):
                    CIRCUIT_TRIPS.labels(upstream_id=selected.id).inc()

            else:
                circuit_breakers.complete_success(reservation)

            status_code = resp_status

            resp_headers["X-RateLimit-Remaining"] = str(remaining)

            resp_headers["X-RateLimit-Reset"] = str(reset_sec)

            return Response(
                content=resp_body,
                status_code=resp_status,
                headers=resp_headers,
            )

        except GatewayError as exc:
            status_code = exc.status_code
            raise

        finally:
            if reservation is not None:
                circuit_breakers.release_reservation(reservation)

            elapsed = time.perf_counter() - start

            REQUEST_COUNT.labels(
                method=request.method,
                route_id=route_id,
                status_code=str(status_code),
                upstream_id=upstream_id,
            ).inc()

            REQUEST_LATENCY.labels(
                method=request.method,
                route_id=route_id,
            ).observe(elapsed)

            logger.info(
                "Request completed",
                extra={
                    "extra_fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "route_id": route_id,
                        "upstream_id": upstream_id,
                        "status_code": status_code,
                        "duration_ms": round(
                            elapsed * 1000,
                            2,
                        ),
                    }
                },
            )

            request_id_ctx.reset(token)

    return app


app = create_app()
