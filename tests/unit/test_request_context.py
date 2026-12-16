"""Tests for request-level configuration consistency."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from gatex.admin.manager import ConfigurationUnavailableError
from gatex.admin.request_context import RequestConfiguration
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.admin.store import ConfigStore
from gatex.core.exceptions import ServiceUnavailableError
from gatex.core.security import hash_api_key
from gatex.models.domain import (
    ApiKeyRecord,
    ConfigSnapshot,
    Route,
    Service,
    Upstream,
)
from gatex.routing.matcher import match_route

PEPPER = "request-context-test-pepper"
RAW_KEY = "gx_live_request_context_test_key"


@pytest.fixture
def configuration():
    service = Service(
        id="svc_test",
        name="request-test-service",
    )

    route = Route(
        id="rte_test",
        service_id=service.id,
        path_prefix="/api/test",
        methods=["GET"],
        required_scope="read",
    )

    upstream = Upstream(
        id="ups_test",
        service_id=service.id,
        url="http://localhost:8080",
    )

    key = ApiKeyRecord(
        id="key_test",
        name="test-client",
        key_hash=hash_api_key(RAW_KEY, PEPPER),
        scopes=["read"],
    )

    return ConfigSnapshot(
        version=1,
        services={service.id: service},
        routes={route.id: route},
        upstreams={upstream.id: upstream},
        api_keys={key.id: key},
    )


@pytest.fixture
def store(configuration):
    runtime = RuntimeConfigurationStore(PEPPER)
    runtime.publish_snapshot(configuration)

    runtime.set_upstream_health(
        "ups_test",
        True,
        expected_generation=runtime.generation,
    )

    return runtime


@pytest.fixture
def context(store):
    return RequestConfiguration.capture(store)


@pytest.fixture
def memory_store():
    return ConfigStore(
        key_pepper=PEPPER,
        allowed_hosts={"localhost", "127.0.0.1"},
        key_cache_ttl_seconds=5,
    )


# --- Configuration capture ---


def test_capture_persistent_configuration(store):
    context = RequestConfiguration.capture(store)

    assert context.store is store
    assert context.version == 1
    assert context.generation == store.generation
    assert context.is_persistent


def test_capture_memory_configuration(memory_store):
    context = RequestConfiguration.capture(memory_store)

    assert context.store is memory_store
    assert context.version == 1
    assert context.generation is None
    assert not context.is_persistent


def test_capture_uninitialized_configuration():
    store = RuntimeConfigurationStore(PEPPER)

    with pytest.raises(ServiceUnavailableError) as error:
        RequestConfiguration.capture(store)

    assert error.value.status_code == 503


def test_capture_unavailable_configuration(store):
    store.mark_unavailable()

    with pytest.raises(ServiceUnavailableError) as error:
        RequestConfiguration.capture(store)

    assert error.value.status_code == 503


def test_capture_after_recovery(store, configuration):
    store.mark_unavailable()

    configuration.version = 2
    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)

    assert context.version == 2
    assert context.generation == store.generation


def test_capture_isolated_snapshot(store, context):
    context.snapshot.services["svc_test"].name = "modified"

    assert store.snapshot().services["svc_test"].name == (
        "request-test-service"
    )


def test_capture_contains_routes(context):
    assert "rte_test" in context.snapshot.routes


def test_capture_contains_upstreams(context):
    assert "ups_test" in context.snapshot.upstreams


def test_capture_contains_api_keys(context):
    assert "key_test" in context.snapshot.api_keys


# --- Generation validation ---


def test_current_generation(context):
    context.ensure_current()


def test_memory_generation_validation(memory_store):
    context = RequestConfiguration.capture(memory_store)
    context.ensure_current()


def test_stale_generation(store, context, configuration):
    configuration.version = 2
    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError) as error:
        context.ensure_current()

    assert error.value.status_code == 503


def test_same_version_republication(
    store,
    context,
    configuration,
):
    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_invalidated_generation(store, context):
    store.mark_unavailable()

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_old_context_remains_invalid_after_recovery(
    store,
    context,
    configuration,
):
    store.mark_unavailable()
    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_new_context_valid_after_recovery(
    store,
    configuration,
):
    store.mark_unavailable()
    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)
    context.ensure_current()


def test_missing_persistent_generation(store):
    context = RequestConfiguration(
        store=store,
        snapshot=store.snapshot(),
        generation=None,
    )

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_health_update_does_not_invalidate_context(
    store,
    context,
):
    store.set_upstream_health(
        "ups_test",
        False,
        expected_generation=store.generation,
    )

    context.ensure_current()


# --- Authentication ---


def test_valid_api_key(context):
    record = context.authenticate_key(RAW_KEY)

    assert record is not None
    assert record.id == "key_test"
    assert record.scopes == ["read"]


@pytest.mark.parametrize(
    "invalid_key",
    [
        None,
        123,
        "",
        "invalid",
        "gx_live_unknown",
        "gx_live_bad key",
        "gx_live_bad\nkey",
        "gx_live_bad\x00key",
        "gx_live_" + "a" * 257,
    ],
)
def test_invalid_api_keys(context, invalid_key):
    assert context.authenticate_key(invalid_key) is None


def test_revoked_api_key(store, configuration):
    configuration.version = 2
    configuration.api_keys["key_test"].revoked = True

    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)

    assert context.authenticate_key(RAW_KEY) is None


def test_expired_api_key(store, configuration):
    configuration.version = 2

    configuration.api_keys["key_test"].expires_at = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)

    assert context.authenticate_key(RAW_KEY) is None


def test_unexpired_api_key(store, configuration):
    configuration.version = 2

    configuration.api_keys["key_test"].expires_at = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    )

    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)

    assert context.authenticate_key(RAW_KEY) is not None


def test_authentication_result_isolated(context):
    record = context.authenticate_key(RAW_KEY)

    assert record is not None
    record.scopes.append("admin")

    second = context.authenticate_key(RAW_KEY)

    assert second is not None
    assert second.scopes == ["read"]


def test_authentication_rejects_stale_context(
    store,
    context,
    configuration,
):
    configuration.version = 2
    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.authenticate_key(RAW_KEY)


def test_authentication_rejects_unavailable_store(
    store,
    context,
):
    store.mark_unavailable()

    with pytest.raises(ServiceUnavailableError):
        context.authenticate_key(RAW_KEY)


def test_authentication_unavailability_translation(
    store,
    context,
):
    with patch.object(
        store,
        "authenticate_key",
        side_effect=ConfigurationUnavailableError(
            "Simulated configuration failure"
        ),
    ), pytest.raises(ServiceUnavailableError) as error:
        context.authenticate_key(RAW_KEY)

    assert error.value.status_code == 503


def test_configuration_change_during_authentication(
    store,
    context,
    configuration,
):
    original = store.authenticate_key

    def authenticate_and_change(raw_key):
        record = original(raw_key)

        configuration.version = 2
        configuration.api_keys["key_test"].revoked = True

        store.publish_snapshot(configuration)

        return record

    with patch.object(
        store,
        "authenticate_key",
        side_effect=authenticate_and_change,
    ), pytest.raises(ServiceUnavailableError):
        context.authenticate_key(RAW_KEY)


# --- Upstream selection ---


def test_healthy_upstream_selection(context):
    upstreams = context.get_healthy_upstreams("svc_test")

    assert len(upstreams) == 1
    assert upstreams[0].id == "ups_test"


def test_unknown_service(context):
    assert context.get_healthy_upstreams("unknown") == []


def test_unhealthy_upstream_excluded(store, context):
    store.set_upstream_health(
        "ups_test",
        False,
        expected_generation=store.generation,
    )

    assert context.get_healthy_upstreams("svc_test") == []


def test_disabled_upstream_excluded(store, configuration):
    configuration.version = 2
    configuration.upstreams["ups_test"].enabled = False

    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)

    assert context.get_healthy_upstreams("svc_test") == []


def test_disabled_service_excluded(store, configuration):
    configuration.version = 2
    configuration.services["svc_test"].enabled = False

    store.publish_snapshot(configuration)

    context = RequestConfiguration.capture(store)

    assert context.get_healthy_upstreams("svc_test") == []


def test_upstream_selection_isolated(context):
    upstreams = context.get_healthy_upstreams("svc_test")
    upstreams[0].url = "http://localhost:9090"

    second = context.get_healthy_upstreams("svc_test")

    assert second[0].url == "http://localhost:8080"


def test_upstream_selection_rejects_stale_context(
    store,
    context,
    configuration,
):
    configuration.version = 2
    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.get_healthy_upstreams("svc_test")


def test_upstream_selection_rejects_unavailable_store(
    store,
    context,
):
    store.mark_unavailable()

    with pytest.raises(ServiceUnavailableError):
        context.get_healthy_upstreams("svc_test")


def test_upstream_unavailability_translation(
    store,
    context,
):
    with patch.object(
        store,
        "get_healthy_upstreams",
        side_effect=ConfigurationUnavailableError(
            "Simulated configuration failure"
        ),
    ), pytest.raises(ServiceUnavailableError) as error:
        context.get_healthy_upstreams("svc_test")

    assert error.value.status_code == 503


def test_configuration_change_during_upstream_selection(
    store,
    context,
    configuration,
):
    original = store.get_healthy_upstreams

    def select_and_change(service_id):
        upstreams = original(service_id)

        configuration.version = 2
        configuration.upstreams["ups_test"].url = (
            "http://localhost:9090"
        )

        store.publish_snapshot(configuration)

        return upstreams

    with patch.object(
        store,
        "get_healthy_upstreams",
        side_effect=select_and_change,
    ), pytest.raises(ServiceUnavailableError):
        context.get_healthy_upstreams("svc_test")


# --- Route matching compatibility ---


def test_route_matching(context):
    route = match_route(
        context.snapshot,
        "GET",
        "/api/test",
    )

    assert route is not None
    assert route.id == "rte_test"


def test_unmatched_route(context):
    assert match_route(
        context.snapshot,
        "GET",
        "/api/unknown",
    ) is None


def test_unmatched_method(context):
    assert match_route(
        context.snapshot,
        "POST",
        "/api/test",
    ) is None


# --- In-memory backward compatibility ---


def test_memory_authentication(memory_store):
    key, raw_key = memory_store.create_api_key(
        "memory-client",
        scopes=["read"],
    )

    context = RequestConfiguration.capture(memory_store)

    record = context.authenticate_key(raw_key)

    assert record is not None
    assert record.id == key.id


def test_memory_invalid_authentication(memory_store):
    context = RequestConfiguration.capture(memory_store)

    assert context.authenticate_key("invalid") is None


def test_memory_revocation(memory_store):
    key, raw_key = memory_store.create_api_key(
        "memory-client",
    )

    context = RequestConfiguration.capture(memory_store)

    memory_store.revoke_api_key(key.id)

    assert context.authenticate_key(raw_key) is None


def test_memory_upstream_selection(memory_store):
    service = memory_store.create_service("memory-service")

    upstream = memory_store.create_upstream(
        service.id,
        "http://localhost:8080",
    )

    context = RequestConfiguration.capture(memory_store)

    upstreams = context.get_healthy_upstreams(service.id)

    assert len(upstreams) == 1
    assert upstreams[0].id == upstream.id


def test_memory_configuration_change(memory_store):
    context = RequestConfiguration.capture(memory_store)

    memory_store.create_service("new-service")

    context.ensure_current()


# --- Request processing scenarios ---


def test_complete_request_configuration_flow(context):
    route = match_route(
        context.snapshot,
        "GET",
        "/api/test",
    )

    assert route is not None

    key = context.authenticate_key(RAW_KEY)

    assert key is not None
    assert route.required_scope in key.scopes

    upstreams = context.get_healthy_upstreams(
        route.service_id
    )

    assert len(upstreams) == 1

    context.ensure_current()


def test_revocation_before_forwarding(
    store,
    context,
    configuration,
):
    assert context.authenticate_key(RAW_KEY) is not None

    configuration.version = 2
    configuration.api_keys["key_test"].revoked = True

    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_route_deletion_before_forwarding(
    store,
    context,
    configuration,
):
    assert match_route(
        context.snapshot,
        "GET",
        "/api/test",
    ) is not None

    configuration.version = 2
    configuration.routes.clear()

    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_endpoint_change_before_forwarding(
    store,
    context,
    configuration,
):
    upstreams = context.get_healthy_upstreams("svc_test")

    assert len(upstreams) == 1

    configuration.version = 2
    configuration.upstreams["ups_test"].url = (
        "http://localhost:9090"
    )

    store.publish_snapshot(configuration)

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()


def test_unavailability_before_forwarding(store, context):
    assert context.authenticate_key(RAW_KEY) is not None

    store.mark_unavailable()

    with pytest.raises(ServiceUnavailableError):
        context.ensure_current()