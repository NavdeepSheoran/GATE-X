"""End-to-end integration tests for GateX proxy, auth, rate limiting, and resilience."""

import asyncio

import httpx
import pytest
from demo_service.app import app as demo_app
from redis.exceptions import RedisError

from gatex.config import Settings
from gatex.main import create_app


class FakeAsyncRedis:
    """Minimal in-memory Redis mock supporting atomic Lua-style fixed-window eval."""

    def __init__(self, fail_mode: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.fail_mode = fail_mode
        self._lock = asyncio.Lock()

    async def eval(self, script: str, numkeys: int, key: str, window: str) -> list[int]:
        if self.fail_mode:
            raise RedisError("Simulated Redis outage")
        async with self._lock:
            self.counts[key] = self.counts.get(key, 0) + 1
            return [self.counts[key], int(window)]

    async def aclose(self) -> None:
        return None


@pytest.fixture
async def gateway_env():
    settings = Settings(
        admin_token="test-admin-token",
        key_pepper="test-pepper",
        allowed_upstream_hosts="demo-upstream",
        circuit_failure_threshold=3,
        circuit_cooldown_seconds=30.0,
    )
    fake_redis = FakeAsyncRedis()
    upstream_transport = httpx.ASGITransport(app=demo_app)
    upstream_client = httpx.AsyncClient(transport=upstream_transport, follow_redirects=False)

    app = create_app(
        settings=settings,
        redis_client=fake_redis,
        http_client=upstream_client,
        enable_health_probes=False,
    )
    gw_transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=gw_transport, base_url="http://gatex") as client:
        yield client, fake_redis, app
    await upstream_client.aclose()


async def _bootstrap_route(
    client: httpx.AsyncClient,
    rate_limit: int = 100,
    timeout: float = 5.0,
    required_scope: str | None = "demo:read",
) -> tuple[str, str]:
    headers = {"X-Admin-Token": "test-admin-token"}
    svc_resp = await client.post("/admin/services", json={"name": "demo"}, headers=headers)
    assert svc_resp.status_code == 201
    svc_id = svc_resp.json()["id"]

    ups_resp = await client.post(
        "/admin/upstreams",
        json={"service_id": svc_id, "url": "http://demo-upstream"},
        headers=headers,
    )
    assert ups_resp.status_code == 201

    rte_resp = await client.post(
        "/admin/routes",
        json={
            "service_id": svc_id,
            "path_prefix": "/api/demo",
            "methods": ["GET", "POST", "PATCH", "DELETE"],
            "required_scope": required_scope,
            "rate_limit_per_minute": rate_limit,
            "timeout_seconds": timeout,
        },
        headers=headers,
    )
    assert rte_resp.status_code == 201

    key_resp = await client.post(
        "/admin/api-keys",
        json={"name": "tester", "scopes": ["demo:read"]},
        headers=headers,
    )
    assert key_resp.status_code == 201
    key_data = key_resp.json()
    return key_data["api_key"], key_data["id"]


@pytest.mark.asyncio
async def test_proxy_methods_and_auth_semantics(gateway_env) -> None:
    client, _, _ = gateway_env
    api_key, key_id = await _bootstrap_route(client)

    # Unmatched route -> 404
    r404 = await client.get("/api/unknown", headers={"X-API-Key": api_key})
    assert r404.status_code == 404

    # Missing key -> 401
    r401 = await client.get("/api/demo/items")
    assert r401.status_code == 401

    # Valid GET, POST, PATCH, DELETE preserve semantics
    for method in ("GET", "POST", "PATCH", "DELETE"):
        resp = await client.request(
            method,
            "/api/demo/items?foo=bar",
            headers={"X-API-Key": api_key},
            content=b'{"ok":true}' if method in ("POST", "PATCH") else b"",
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["method"] == method
        assert payload["path"] == "/api/demo/items"
        assert payload["query"] == {"foo": "bar"}
        assert "X-Request-ID" in resp.headers

    # Revoke key -> fails with 401
    del_resp = await client.delete(
        f"/admin/api-keys/{key_id}",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert del_resp.status_code == 204
    r_revoked = await client.get("/api/demo/items", headers={"X-API-Key": api_key})
    assert r_revoked.status_code == 401


@pytest.mark.asyncio
async def test_insufficient_scope_returns_403(gateway_env) -> None:
    client, _, _ = gateway_env
    await _bootstrap_route(client, required_scope="demo:write")
    # Key only has demo:read
    key_resp = await client.post(
        "/admin/api-keys",
        json={"name": "reader", "scopes": ["demo:read"]},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    reader_key = key_resp.json()["api_key"]
    resp = await client.get("/api/demo/items", headers={"X-API-Key": reader_key})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_rate_limit_and_redis_fail_closed(gateway_env) -> None:
    client, fake_redis, _ = gateway_env
    api_key, _ = await _bootstrap_route(client, rate_limit=5)

    results = await asyncio.gather(
        *(
            client.get("/api/demo/items", headers={"X-API-Key": api_key})
            for _ in range(10)
        )
    )
    codes = [r.status_code for r in results]
    assert codes.count(200) == 5
    assert codes.count(429) == 5
    for r in results:
        if r.status_code == 429:
            assert "Retry-After" in r.headers

    # Redis outage -> fail closed with 503
    fake_redis.fail_mode = True
    outage_resp = await client.get("/api/demo/items", headers={"X-API-Key": api_key})
    assert outage_resp.status_code == 503


@pytest.mark.asyncio
async def test_circuit_breaker_opens_on_upstream_failures(gateway_env) -> None:
    client, _, _ = gateway_env
    api_key, _ = await _bootstrap_route(client)

    # 3 consecutive 500s trip the circuit (threshold=3)
    for _ in range(3):
        resp = await client.get("/api/demo/fail", headers={"X-API-Key": api_key})
        assert resp.status_code == 500

    # Next request fails fast with 503 (no eligible upstream)
    fast_fail = await client.get("/api/demo/items", headers={"X-API-Key": api_key})
    assert fast_fail.status_code == 503

