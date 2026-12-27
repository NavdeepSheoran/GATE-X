"""Persistent gateway security and concurrency integration tests."""

import asyncio

import pytest

pytest.importorskip("asyncpg")

from test_gateway_security import ControlledRedis  # noqa: E402
from test_persistent_gateway_e2e import (  # noqa: E402
    ADMIN_HEADERS,
    PROXY_PATH,
    assert_version,
    bootstrap,
    key_headers,
)
from test_persistent_gateway_e2e import gateway as gateway_fixture  # noqa: E402
from test_service_repository import database as database_fixture  # noqa: E402
from test_service_repository import pytestmark as database_pytestmark  # noqa: E402

database = database_fixture
gateway = gateway_fixture
pytestmark = database_pytestmark


def _install_forward_recorder(app, monkeypatch) -> list[tuple[str, str]]:
    """Record actual upstream proxy forwarding calls without mocking proxy behavior."""
    forwarded: list[tuple[str, str]] = []
    original_forward = app.state.proxy.forward

    async def recorded_forward(*args, **kwargs):
        method = kwargs.get("method") if "method" in kwargs else args[0]
        target_url = kwargs.get("target_url") if "target_url" in kwargs else args[1]
        forwarded.append((method, target_url))
        return await original_forward(*args, **kwargs)

    monkeypatch.setattr(app.state.proxy, "forward", recorded_forward)
    return forwarded


async def test_inflight_proxy_fails_closed_on_persistent_key_revocation(
    gateway,  # noqa: F811
    monkeypatch,
):
    """An in-flight request invalidated by persistent key revocation must not forward."""
    app, client, _, _, _ = gateway
    forwarded = _install_forward_recorder(app, monkeypatch)

    _, _, _, key = await bootstrap(gateway)

    baseline = await client.get(PROXY_PATH, headers=key_headers(key))
    assert baseline.status_code == 200
    assert len(forwarded) == 1

    controlled_redis = ControlledRedis()
    controlled_redis.pause = True
    app.state.rate_limiter.set_client(controlled_redis)

    inflight_task = asyncio.create_task(
        client.get(PROXY_PATH, headers=key_headers(key))
    )

    try:
        await asyncio.wait_for(controlled_redis.entered.wait(), timeout=5)
        assert len(forwarded) == 1

        revoke_resp = await client.delete(
            f"/admin/api-keys/{key['id']}",
            headers=ADMIN_HEADERS,
        )
        assert revoke_resp.status_code == 204

        persisted = await app.state.configuration_repository.load_snapshot()
        assert persisted.api_keys[key["id"]].revoked is True

        await assert_version(app, 6)

        controlled_redis.release.set()
        stale_resp = await asyncio.wait_for(inflight_task, timeout=5)
        assert stale_resp.status_code == 503
        assert len(forwarded) == 1

        controlled_redis.pause = False
        subsequent = await client.get(PROXY_PATH, headers=key_headers(key))
        assert subsequent.status_code == 401
        assert len(forwarded) == 1

        await assert_version(app, 6)
    finally:
        controlled_redis.release.set()
        if not inflight_task.done():
            inflight_task.cancel()
        await asyncio.gather(inflight_task, return_exceptions=True)


async def test_inflight_proxy_fails_closed_on_persistent_service_disablement(
    gateway,  # noqa: F811
    monkeypatch,
):
    """An in-flight request invalidated by persistent service disablement must not forward."""
    app, client, _, _, _ = gateway
    forwarded = _install_forward_recorder(app, monkeypatch)

    service, _, _, key = await bootstrap(gateway)

    controlled_redis = ControlledRedis()
    controlled_redis.pause = True
    app.state.rate_limiter.set_client(controlled_redis)

    inflight_task = asyncio.create_task(
        client.get(PROXY_PATH, headers=key_headers(key))
    )

    try:
        await asyncio.wait_for(controlled_redis.entered.wait(), timeout=5)
        assert len(forwarded) == 0

        disable_resp = await client.patch(
            f"/admin/services/{service['id']}",
            headers=ADMIN_HEADERS,
            json={"enabled": False},
        )
        assert disable_resp.status_code == 200
        assert disable_resp.json()["enabled"] is False

        persisted = await app.state.configuration_repository.load_snapshot()
        assert persisted.services[service["id"]].enabled is False

        snapshot = await assert_version(app, 6)
        assert snapshot.services[service["id"]].enabled is False

        controlled_redis.release.set()
        stale_resp = await asyncio.wait_for(inflight_task, timeout=5)
        assert stale_resp.status_code == 503
        assert len(forwarded) == 0

        controlled_redis.pause = False
        subsequent = await client.get(PROXY_PATH, headers=key_headers(key))
        assert subsequent.status_code == 404
        assert len(forwarded) == 0

        await assert_version(app, 6)
    finally:
        controlled_redis.release.set()
        if not inflight_task.done():
            inflight_task.cancel()
        await asyncio.gather(inflight_task, return_exceptions=True)


async def test_proxy_fails_closed_while_persistent_publication_in_progress(
    gateway,  # noqa: F811
    monkeypatch,
):
    """Proxy requests arriving during snapshot publication must fail closed with 503."""
    app, client, _, _, _ = gateway
    forwarded = _install_forward_recorder(app, monkeypatch)

    service, _, _, key = await bootstrap(gateway)

    baseline = await client.get(PROXY_PATH, headers=key_headers(key))
    assert baseline.status_code == 200
    assert len(forwarded) == 1

    repository = app.state.configuration_repository
    manager = app.state.configuration_manager
    runtime = app.state.store
    original_load = repository.load_snapshot

    publication_started = asyncio.Event()
    allow_publication = asyncio.Event()

    async def delayed_load_snapshot():
        publication_started.set()
        await asyncio.wait_for(allow_publication.wait(), timeout=5)
        return await original_load()

    monkeypatch.setattr(repository, "load_snapshot", delayed_load_snapshot)

    admin_task = asyncio.create_task(
        client.patch(
            f"/admin/services/{service['id']}",
            headers=ADMIN_HEADERS,
            json={"description": "publication-in-progress"},
        )
    )

    try:
        await asyncio.wait_for(publication_started.wait(), timeout=5)

        # Database write has committed while runtime publication is still pending.
        assert await repository.get_current_version() == 6
        assert not manager.is_available
        assert not runtime.is_available

        during_pub = await asyncio.wait_for(
            asyncio.gather(
                *(client.get(PROXY_PATH, headers=key_headers(key)) for _ in range(3))
            ),
            timeout=5,
        )
        assert all(resp.status_code == 503 for resp in during_pub)
        assert len(forwarded) == 1

        allow_publication.set()
        admin_resp = await asyncio.wait_for(admin_task, timeout=5)
        assert admin_resp.status_code == 200
        assert admin_resp.json()["description"] == "publication-in-progress"

        await assert_version(app, 6)

        after_pub = await client.get(PROXY_PATH, headers=key_headers(key))
        assert after_pub.status_code == 200
        assert len(forwarded) == 2
    finally:
        allow_publication.set()
        if not admin_task.done():
            admin_task.cancel()
        await asyncio.gather(admin_task, return_exceptions=True)


async def test_concurrent_proxy_and_persistent_admin_write_consistency(
    gateway,  # noqa: F811
    monkeypatch,
):
    """Concurrent proxy traffic and persistent admin writes never yield 500s or stale forwards."""
    app, client, _, _, _ = gateway
    forwarded = _install_forward_recorder(app, monkeypatch)

    service, _, _, key = await bootstrap(gateway)

    repository = app.state.configuration_repository
    original_load = repository.load_snapshot
    publication_started = asyncio.Event()
    allow_publication = asyncio.Event()

    async def gated_load_snapshot():
        publication_started.set()
        await asyncio.wait_for(allow_publication.wait(), timeout=5)
        return await original_load()

    monkeypatch.setattr(repository, "load_snapshot", gated_load_snapshot)

    controlled_redis = ControlledRedis()
    controlled_redis.pause = True
    app.state.rate_limiter.set_client(controlled_redis)

    # Pre-write request paused before forwarding; it must fail closed once publication starts.
    pre_write_task = asyncio.create_task(
        client.get(PROXY_PATH, headers=key_headers(key))
    )
    admin_task = None

    try:
        await asyncio.wait_for(controlled_redis.entered.wait(), timeout=5)

        admin_task = asyncio.create_task(
            client.patch(
                f"/admin/services/{service['id']}",
                headers=ADMIN_HEADERS,
                json={"description": "concurrent-metadata-update"},
            )
        )
        await asyncio.wait_for(publication_started.wait(), timeout=5)

        # Release the pre-write request while publication is in progress; it must not forward.
        controlled_redis.pause = False
        controlled_redis.release.set()

        mid_flight_tasks = [
            asyncio.create_task(client.get(PROXY_PATH, headers=key_headers(key)))
            for _ in range(4)
        ]
        mid_results = await asyncio.wait_for(
            asyncio.gather(pre_write_task, *mid_flight_tasks),
            timeout=5,
        )
        assert all(resp.status_code == 503 for resp in mid_results)
        assert len(forwarded) == 0

        allow_publication.set()
        admin_resp = await asyncio.wait_for(admin_task, timeout=5)
        assert admin_resp.status_code == 200

        await assert_version(app, 6)

        post_results = await asyncio.wait_for(
            asyncio.gather(
                *(client.get(PROXY_PATH, headers=key_headers(key)) for _ in range(4))
            ),
            timeout=5,
        )
        assert all(resp.status_code == 200 for resp in post_results)
        assert len(forwarded) == 4
    finally:
        controlled_redis.release.set()
        allow_publication.set()
        tasks = [pre_write_task]
        if admin_task is not None:
            tasks.append(admin_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
