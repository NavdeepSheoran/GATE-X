"""GateX FastAPI application entrypoint."""

import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from gatex import __version__
from gatex.admin.router import router as admin_router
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
from gatex.resilience.circuit_breaker import CircuitBreakerRegistry, CircuitState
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

    store = ConfigStore(
        key_pepper=cfg.key_pepper,
        allowed_hosts=cfg.allowed_hosts_set,
        key_cache_ttl_seconds=cfg.key_cache_ttl_seconds,
    )
    balancer = WeightedRoundRobinBalancer()
    circuit_breakers = CircuitBreakerRegistry(
        failure_threshold=cfg.circuit_failure_threshold,
        cooldown_seconds=cfg.circuit_cooldown_seconds,
    )
    rate_limiter = RedisFixedWindowLimiter(redis_client=redis_client, window_seconds=60)

    owns_http_client = http_client is None
    owns_redis = redis_client is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            app.state.database_pool = None
            if cfg.database_enabled:
                from gatex.db.pool import create_database_pool

                database_pool = create_database_pool(cfg)
                stack.push_async_callback(database_pool.close)
                await database_pool.start()
                if not await database_pool.health_check():
                    raise RuntimeError("PostgreSQL startup health check failed")
                app.state.database_pool = database_pool
                stack.callback(setattr, app.state, "database_pool", None)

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
                    app.state.redis = Redis.from_url(cfg.redis_url, decode_responses=False)
                    stack.push_async_callback(app.state.redis.aclose)
                    rate_limiter.set_client(app.state.redis)
                except Exception:
                    app.state.redis = None
            else:
                app.state.redis = redis_client

            health_checker = HealthChecker(
                store=store,
                client=client,
                interval_seconds=cfg.health_probe_interval_seconds,
            )
            app.state.health_checker = health_checker
            stack.push_async_callback(health_checker.stop)
            if enable_health_probes:
                health_checker.start()

            yield

    app = FastAPI(title="GateX API Gateway", version=__version__, lifespan=lifespan)
    app.state.database_pool = None
    app.state.settings = cfg
    app.state.store = store
    app.state.balancer = balancer
    app.state.circuit_breakers = circuit_breakers
    app.state.rate_limiter = rate_limiter
    if http_client is not None:
        app.state.http_client = http_client
        app.state.proxy = ProxyClient(http_client)

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(_: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.error_code, "detail": exc.detail},
            headers=exc.headers,
        )

    app.include_router(admin_router)

    @app.get("/health", response_model=HealthResponse, tags=["internal"])
    def health() -> HealthResponse:
        snap = store.snapshot()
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
        return Response(content=payload, media_type=content_type)

    @app.api_route(
        "/api/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        tags=["proxy"],
    )
    async def proxy_api(request: Request, path: str) -> Response:
        start = time.perf_counter()
        req_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        token = request_id_ctx.set(req_id)

        route_id = "unmatched"
        upstream_id = "none"
        status_code = 500

        try:
            snap = store.snapshot()
            full_path = f"/api/{path}" if path else "/api"
            route = match_route(snap, request.method, full_path)
            if route is None:
                raise RouteNotFoundError()
            route_id = route.id

            # Authentication & Scope check
            key_id = "anonymous"
            if route.auth_required:
                raw_key = _extract_api_key(request)
                if not raw_key:
                    raise UnauthorizedError()
                key_record = store.authenticate_key(raw_key)
                if key_record is None:
                    raise UnauthorizedError()
                key_id = key_record.id
                if route.required_scope and route.required_scope not in key_record.scopes:
                    raise ForbiddenError(
                        f"Missing required scope: {route.required_scope}"
                    )

            # Rate limiting (atomic Redis fixed-window, fail closed)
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

            # Bound request size
            body = await request.body()
            if len(body) > cfg.max_request_body_bytes:
                raise PayloadTooLargeError()

            # Upstream selection (healthy + circuit breaker open check)
            healthy_upstreams = store.get_healthy_upstreams(route.service_id)
            eligible = [
                u for u in healthy_upstreams if circuit_breakers.allow_request(u.id)
            ]
            selected = balancer.select(route.service_id, eligible)
            if selected is None:
                raise ServiceUnavailableError()
            upstream_id = selected.id

            # Build target path
            forward_path = full_path
            if route.strip_prefix and full_path.startswith(route.path_prefix):
                forward_path = full_path[len(route.path_prefix) :] or "/"
                if not forward_path.startswith("/"):
                    forward_path = "/" + forward_path

            target_url = f"{selected.url.rstrip('/')}{forward_path}"
            client_host = request.client.host if request.client else None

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
                prev_state = circuit_breakers.get_state(selected.id)
                circuit_breakers.record_failure(selected.id)
                if (
                    prev_state != CircuitState.OPEN
                    and circuit_breakers.get_state(selected.id) == CircuitState.OPEN
                ):
                    CIRCUIT_TRIPS.labels(upstream_id=selected.id).inc()
                raise

            if resp_status >= 500:
                prev_state = circuit_breakers.get_state(selected.id)
                circuit_breakers.record_failure(selected.id)
                if (
                    prev_state != CircuitState.OPEN
                    and circuit_breakers.get_state(selected.id) == CircuitState.OPEN
                ):
                    CIRCUIT_TRIPS.labels(upstream_id=selected.id).inc()
            else:
                circuit_breakers.record_success(selected.id)

            status_code = resp_status
            resp_headers["X-RateLimit-Remaining"] = str(remaining)
            resp_headers["X-RateLimit-Reset"] = str(reset_sec)
            return Response(content=resp_body, status_code=resp_status, headers=resp_headers)

        except GatewayError as exc:
            status_code = exc.status_code
            raise
        finally:
            elapsed = time.perf_counter() - start
            REQUEST_COUNT.labels(
                method=request.method,
                route_id=route_id,
                status_code=str(status_code),
                upstream_id=upstream_id,
            ).inc()
            REQUEST_LATENCY.labels(method=request.method, route_id=route_id).observe(elapsed)
            logger.info(
                "Request completed",
                extra={
                    "extra_fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "route_id": route_id,
                        "upstream_id": upstream_id,
                        "status_code": status_code,
                        "duration_ms": round(elapsed * 1000, 2),
                    }
                },
            )
            request_id_ctx.reset(token)

    return app


app = create_app()
