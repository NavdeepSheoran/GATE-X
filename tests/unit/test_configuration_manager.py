"""Unit tests for persistent configuration coordination."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from gatex.admin.manager import (
    ConfigurationManager,
    ConfigurationPublicationError,
    ConfigurationUnavailableError,
    PersistentConfigurationBackend,
)
from gatex.models.domain import ConfigSnapshot


@pytest.fixture
def repository():
    repo = Mock()
    repo.load_snapshot = AsyncMock(
        return_value=ConfigSnapshot(version=1)
    )

    repo.services = Mock()
    repo.services.create_service = AsyncMock()
    repo.services.list_services = AsyncMock(return_value=[])
    repo.services.update_service = AsyncMock()
    repo.services.delete_service = AsyncMock(return_value=True)

    repo.routes = Mock()
    repo.routes.create_route = AsyncMock()

    repo.upstreams = Mock()
    repo.upstreams.create_upstream = AsyncMock()

    repo.api_keys = Mock()
    repo.api_keys.create_api_key = AsyncMock()
    repo.api_keys.revoke_api_key = AsyncMock(return_value=True)

    return repo


@pytest.fixture
def publisher():
    return Mock()


@pytest.fixture
def manager(repository, publisher):
    return ConfigurationManager(repository, publisher)


@pytest.fixture
def backend(repository, manager):
    return PersistentConfigurationBackend(repository, manager)


def test_initial_state(manager):
    assert manager.is_initialized is False
    assert manager.is_available is False
    assert manager.version == 0


async def test_initialize(manager, repository, publisher):
    snapshot = await manager.initialize()

    assert snapshot.version == 1
    assert manager.is_initialized is True
    assert manager.is_available is True
    assert manager.version == 1

    repository.load_snapshot.assert_awaited_once()
    publisher.publish_snapshot.assert_called_once_with(snapshot)


async def test_initialize_with_existing_version(manager, repository):
    repository.load_snapshot.return_value = ConfigSnapshot(version=15)

    snapshot = await manager.initialize()

    assert snapshot.version == 15
    assert manager.version == 15
    assert manager.is_available is True


async def test_initialize_database_failure(manager, repository):
    repository.load_snapshot.side_effect = OSError(
        "Database unavailable"
    )

    with pytest.raises(ConfigurationPublicationError):
        await manager.initialize()

    assert manager.is_initialized is False
    assert manager.is_available is False
    assert manager.version == 0


async def test_initialize_publication_failure(manager, publisher):
    publisher.publish_snapshot.side_effect = RuntimeError(
        "Publication failed"
    )

    with pytest.raises(ConfigurationPublicationError):
        await manager.initialize()

    assert manager.is_initialized is False
    assert manager.is_available is False


@pytest.mark.parametrize(
    "version",
    [0, -1, True, False, 1.5, "1", None],
)
async def test_invalid_snapshot_version(
    manager,
    repository,
    version,
):
    repository.load_snapshot.return_value = ConfigSnapshot(
        version=version
    )

    with pytest.raises(
        ConfigurationPublicationError,
        match="Invalid configuration snapshot version",
    ):
        await manager.initialize()

    assert manager.is_available is False


async def test_refresh_new_version(manager, repository, publisher):
    await manager.initialize()

    repository.load_snapshot.return_value = ConfigSnapshot(version=2)

    snapshot = await manager.refresh()

    assert snapshot.version == 2
    assert manager.version == 2
    assert manager.is_available is True
    assert publisher.publish_snapshot.call_count == 2


async def test_refresh_same_version(manager):
    await manager.initialize()
    snapshot = await manager.refresh()

    assert snapshot.version == 1
    assert manager.version == 1
    assert manager.is_available is True


async def test_refresh_version_regression(manager, repository):
    repository.load_snapshot.return_value = ConfigSnapshot(version=5)
    await manager.initialize()

    repository.load_snapshot.return_value = ConfigSnapshot(version=4)

    with pytest.raises(
        ConfigurationPublicationError,
        match="Configuration version moved backwards",
    ):
        await manager.refresh()

    assert manager.version == 5
    assert manager.is_available is False


async def test_refresh_failure_preserves_version(manager, repository):
    await manager.initialize()

    repository.load_snapshot.side_effect = OSError(
        "Connection lost"
    )

    with pytest.raises(ConfigurationPublicationError):
        await manager.refresh()

    assert manager.version == 1
    assert manager.is_initialized is True
    assert manager.is_available is False


async def test_refresh_recovery(manager, repository):
    await manager.initialize()

    repository.load_snapshot.side_effect = OSError(
        "Connection lost"
    )

    with pytest.raises(ConfigurationPublicationError):
        await manager.refresh()

    repository.load_snapshot.side_effect = None
    repository.load_snapshot.return_value = ConfigSnapshot(version=3)

    snapshot = await manager.refresh()

    assert snapshot.version == 3
    assert manager.version == 3
    assert manager.is_available is True


async def test_write_before_initialization(manager):
    operation = AsyncMock()

    with pytest.raises(ConfigurationUnavailableError):
        await manager.execute_write(operation)

    operation.assert_not_awaited()


async def test_successful_write(manager, repository, publisher):
    await manager.initialize()

    async def operation():
        assert manager.is_available is False

        repository.load_snapshot.return_value = ConfigSnapshot(
            version=2
        )

        return "created"

    result = await manager.execute_write(operation)

    assert result == "created"
    assert manager.version == 2
    assert manager.is_available is True
    assert publisher.publish_snapshot.call_count == 2


async def test_write_preserves_return_value(manager):
    await manager.initialize()

    expected = object()
    operation = AsyncMock(return_value=expected)

    result = await manager.execute_write(operation)

    assert result is expected
    operation.assert_awaited_once()


async def test_write_failure_refreshes_configuration(
    manager,
    repository,
):
    await manager.initialize()

    operation = AsyncMock(
        side_effect=ValueError("Invalid configuration")
    )

    with pytest.raises(ValueError, match="Invalid configuration"):
        await manager.execute_write(operation)

    assert repository.load_snapshot.await_count == 2
    assert manager.is_available is True
    assert manager.version == 1


async def test_write_failure_and_refresh_failure(
    manager,
    repository,
):
    await manager.initialize()

    repository.load_snapshot.side_effect = OSError(
        "Database unavailable"
    )

    operation = AsyncMock(
        side_effect=ValueError("Write failed")
    )

    with pytest.raises(ValueError, match="Write failed"):
        await manager.execute_write(operation)

    assert manager.is_available is False
    assert manager.version == 1


async def test_committed_write_publication_failure(
    manager,
    repository,
):
    await manager.initialize()

    committed = False

    async def operation():
        nonlocal committed

        committed = True
        repository.load_snapshot.side_effect = OSError(
            "Refresh failed after commit"
        )

        return "created"

    with pytest.raises(ConfigurationPublicationError):
        await manager.execute_write(operation)

    assert committed is True
    assert manager.is_available is False
    assert manager.version == 1


async def test_write_blocked_after_publication_failure(
    manager,
    repository,
):
    await manager.initialize()

    repository.load_snapshot.side_effect = OSError(
        "Refresh failed"
    )

    with pytest.raises(ConfigurationPublicationError):
        await manager.execute_write(
            AsyncMock(return_value=True)
        )

    operation = AsyncMock()

    with pytest.raises(ConfigurationUnavailableError):
        await manager.execute_write(operation)

    operation.assert_not_awaited()


async def test_recovery_after_committed_write_failure(
    manager,
    repository,
):
    await manager.initialize()

    repository.load_snapshot.side_effect = OSError(
        "Refresh failed"
    )

    with pytest.raises(ConfigurationPublicationError):
        await manager.execute_write(
            AsyncMock(return_value=True)
        )

    repository.load_snapshot.side_effect = None
    repository.load_snapshot.return_value = ConfigSnapshot(version=2)

    await manager.refresh()

    assert manager.is_available is True
    assert manager.version == 2


async def test_concurrent_writes_are_serialized(
    manager,
    repository,
):
    await manager.initialize()

    active_writes = 0
    maximum_active_writes = 0
    completed_writes = 0

    async def operation():
        nonlocal active_writes
        nonlocal maximum_active_writes
        nonlocal completed_writes

        active_writes += 1
        maximum_active_writes = max(
            maximum_active_writes,
            active_writes,
        )

        try:
            await asyncio.sleep(0)

            completed_writes += 1

            repository.load_snapshot.return_value = ConfigSnapshot(
                version=completed_writes + 1
            )

            return completed_writes

        finally:
            active_writes -= 1

    results = await asyncio.gather(
        *(
            manager.execute_write(operation)
            for _ in range(20)
        )
    )

    assert maximum_active_writes == 1
    assert completed_writes == 20
    assert sorted(results) == list(range(1, 21))
    assert manager.version == 21
    assert manager.is_available is True


async def test_refresh_waits_for_active_write(
    manager,
    repository,
):
    await manager.initialize()

    started = asyncio.Event()
    release = asyncio.Event()

    async def operation():
        started.set()
        await release.wait()

        repository.load_snapshot.return_value = ConfigSnapshot(
            version=2
        )

        return True

    write_task = asyncio.create_task(
        manager.execute_write(operation)
    )

    await asyncio.wait_for(started.wait(), timeout=2)

    refresh_task = asyncio.create_task(manager.refresh())

    try:
        await asyncio.sleep(0)
        assert refresh_task.done() is False

    finally:
        release.set()

        result, snapshot = await asyncio.wait_for(
            asyncio.gather(write_task, refresh_task),
            timeout=2,
        )

    assert result is True
    assert snapshot.version == 2
    assert manager.is_available is True


async def test_cancelled_write_marks_unavailable(manager):
    await manager.initialize()

    started = asyncio.Event()

    async def operation():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        manager.execute_write(operation)
    )

    await asyncio.wait_for(started.wait(), timeout=2)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.is_available is False
    assert manager.version == 1


async def test_cancelled_refresh_marks_unavailable(
    manager,
    repository,
):
    await manager.initialize()

    started = asyncio.Event()

    async def load_snapshot():
        started.set()
        await asyncio.Event().wait()

    repository.load_snapshot.side_effect = load_snapshot

    task = asyncio.create_task(manager.refresh())

    await asyncio.wait_for(started.wait(), timeout=2)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.is_available is False
    assert manager.version == 1


async def test_cancelled_write_can_recover(
    manager,
    repository,
):
    await manager.initialize()

    operation = AsyncMock(
        side_effect=asyncio.CancelledError()
    )

    with pytest.raises(asyncio.CancelledError):
        await manager.execute_write(operation)

    repository.load_snapshot.return_value = ConfigSnapshot(version=2)

    await manager.refresh()

    assert manager.is_available is True
    assert manager.version == 2


async def test_shutdown(manager, publisher):
    await manager.initialize()

    await manager.shutdown()

    assert manager.is_initialized is False
    assert manager.is_available is False
    assert manager.version == 1

    publisher.mark_unavailable.assert_called()


async def test_shutdown_before_initialization(manager):
    await manager.shutdown()

    assert manager.is_initialized is False
    assert manager.is_available is False
    assert manager.version == 0


async def test_repeated_shutdown(manager):
    await manager.initialize()

    await manager.shutdown()
    await manager.shutdown()

    assert manager.is_initialized is False
    assert manager.is_available is False


async def test_write_after_shutdown(manager):
    await manager.initialize()
    await manager.shutdown()

    operation = AsyncMock()

    with pytest.raises(ConfigurationUnavailableError):
        await manager.execute_write(operation)

    operation.assert_not_awaited()


async def test_reinitialize_after_shutdown(manager, repository):
    await manager.initialize()
    await manager.shutdown()

    repository.load_snapshot.return_value = ConfigSnapshot(version=2)

    await manager.initialize()

    assert manager.is_initialized is True
    assert manager.is_available is True
    assert manager.version == 2


async def test_backend_create_service(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    expected = Mock()
    repository.services.create_service.return_value = expected

    result = await backend.create_service(
        name="payments",
        description="Payment service",
        enabled=False,
    )

    assert result is expected

    repository.services.create_service.assert_awaited_once_with(
        name="payments",
        description="Payment service",
        enabled=False,
    )


async def test_backend_list_services(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    expected = [Mock(), Mock()]
    repository.services.list_services.return_value = expected

    result = await backend.list_services()

    assert result is expected

    repository.services.list_services.assert_awaited_once()
    assert repository.load_snapshot.await_count == 1


async def test_backend_update_service(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    expected = Mock()
    repository.services.update_service.return_value = expected

    result = await backend.update_service(
        service_id="svc_123",
        name="updated",
        description="Updated service",
        enabled=False,
    )

    assert result is expected

    repository.services.update_service.assert_awaited_once_with(
        service_id="svc_123",
        name="updated",
        description="Updated service",
        enabled=False,
    )


async def test_backend_delete_service(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    result = await backend.delete_service("svc_123")

    assert result is True

    repository.services.delete_service.assert_awaited_once_with(
        service_id="svc_123"
    )


async def test_backend_create_route(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    expected = Mock()
    repository.routes.create_route.return_value = expected

    result = await backend.create_route(
        service_id="svc_123",
        path_prefix="/payments",
        methods=["GET", "POST"],
        required_scope="payments:read",
        rate_limit_per_minute=200,
        timeout_seconds=3.5,
        strip_prefix=True,
        auth_required=True,
        enabled=False,
    )

    assert result is expected

    repository.routes.create_route.assert_awaited_once_with(
        service_id="svc_123",
        path_prefix="/payments",
        methods=["GET", "POST"],
        required_scope="payments:read",
        rate_limit_per_minute=200,
        timeout_seconds=3.5,
        strip_prefix=True,
        auth_required=True,
        enabled=False,
    )


async def test_backend_create_upstream(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    expected = Mock()
    repository.upstreams.create_upstream.return_value = expected

    result = await backend.create_upstream(
        service_id="svc_123",
        url="http://localhost:8080",
        weight=5,
        health_path="/ready",
        enabled=False,
    )

    assert result is expected

    repository.upstreams.create_upstream.assert_awaited_once_with(
        service_id="svc_123",
        url="http://localhost:8080",
        weight=5,
        health_path="/ready",
        enabled=False,
    )


async def test_backend_create_api_key(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    expiration = datetime(
        2030,
        1,
        1,
        tzinfo=timezone.utc,
    )

    expected = (Mock(), "gx_live_test_key")

    repository.api_keys.create_api_key.return_value = expected

    result = await backend.create_api_key(
        name="payment-client",
        scopes=["payments:read"],
        expires_at=expiration,
    )

    assert result is expected

    repository.api_keys.create_api_key.assert_awaited_once_with(
        name="payment-client",
        scopes=["payments:read"],
        expires_at=expiration,
    )


async def test_backend_revoke_api_key(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    result = await backend.revoke_api_key("key_123")

    assert result is True

    repository.api_keys.revoke_api_key.assert_awaited_once_with(
        key_id="key_123"
    )


async def test_backend_write_before_initialization(
    backend,
    repository,
):
    with pytest.raises(ConfigurationUnavailableError):
        await backend.create_service("payments")

    repository.services.create_service.assert_not_awaited()


async def test_backend_repository_error_propagates(
    backend,
    manager,
    repository,
):
    await manager.initialize()

    repository.services.create_service.side_effect = ValueError(
        "Duplicate service"
    )

    with pytest.raises(ValueError, match="Duplicate service"):
        await backend.create_service("payments")

    assert manager.is_available is True


async def test_backend_write_triggers_snapshot_refresh(
    backend,
    manager,
    repository,
    publisher,
):
    await manager.initialize()

    repository.load_snapshot.return_value = ConfigSnapshot(version=2)

    await backend.create_service("payments")

    assert manager.version == 2
    assert manager.is_available is True
    assert repository.load_snapshot.await_count == 2
    assert publisher.publish_snapshot.call_count == 2