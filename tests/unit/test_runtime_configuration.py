"""Unit tests for atomic runtime configuration publication."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from gatex.admin.manager import (
    ConfigurationPublicationError,
    ConfigurationUnavailableError,
)
from gatex.admin.runtime import RuntimeConfigurationStore
from gatex.core.security import generate_api_key, hash_api_key
from gatex.models.domain import (
    ApiKeyRecord,
    ConfigSnapshot,
    Route,
    Service,
    Upstream,
)

PEPPER = "runtime-unit-test-pepper"


@pytest.fixture
def store():
    return RuntimeConfigurationStore(PEPPER)


@pytest.fixture
def raw_key():
    return generate_api_key()


@pytest.fixture
def configuration(raw_key):
    service = Service(
        id="svc_test",
        name="payment-service",
    )

    route = Route(
        id="rte_test",
        service_id=service.id,
        path_prefix="/api/payments",
        methods=["GET", "POST"],
        required_scope="payments:read",
    )

    upstream = Upstream(
        id="ups_test",
        service_id=service.id,
        url="http://localhost:8080",
        weight=5,
        health_path="/health",
    )

    record = ApiKeyRecord(
        id="key_test",
        name="payment-client",
        key_hash=hash_api_key(raw_key, PEPPER),
        scopes=["payments:read"],
    )

    return ConfigSnapshot(
        version=5,
        services={service.id: service},
        routes={route.id: route},
        upstreams={upstream.id: upstream},
        api_keys={record.id: record},
    )


# --- Initialization ---


def test_initial_state(store):
    assert store.is_available is False
    assert store.version == 0
    assert store.generation == 0


@pytest.mark.parametrize("pepper", ["", " ", None, 123])
def test_invalid_pepper(pepper):
    with pytest.raises(ValueError):
        RuntimeConfigurationStore(pepper)


def test_snapshot_before_publication(store):
    with pytest.raises(ConfigurationUnavailableError):
        store.snapshot()


def test_capture_before_publication(store):
    with pytest.raises(ConfigurationUnavailableError):
        store.capture_snapshot()


def test_authentication_before_publication(store, raw_key):
    with pytest.raises(ConfigurationUnavailableError):
        store.authenticate_key(raw_key)


def test_upstreams_before_publication(store):
    with pytest.raises(ConfigurationUnavailableError):
        store.get_healthy_upstreams("svc_test")


# --- Snapshot publication ---


def test_publish_empty_snapshot(store):
    store.publish_snapshot(ConfigSnapshot(version=1))

    assert store.is_available
    assert store.version == 1
    assert store.generation == 1

    snapshot = store.snapshot()

    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert snapshot.api_keys == {}


def test_publish_populated_snapshot(store, configuration):
    store.publish_snapshot(configuration)

    snapshot = store.snapshot()

    assert snapshot.version == 5
    assert len(snapshot.services) == 1
    assert len(snapshot.routes) == 1
    assert len(snapshot.upstreams) == 1
    assert len(snapshot.api_keys) == 1


def test_publish_new_version(store, configuration):
    store.publish_snapshot(configuration)

    configuration.version = 6
    store.publish_snapshot(configuration)

    assert store.version == 6
    assert store.generation == 2


def test_publish_same_version(store, configuration):
    store.publish_snapshot(configuration)
    store.publish_snapshot(configuration)

    assert store.version == 5
    assert store.generation == 2


def test_reject_version_regression(store, configuration):
    store.publish_snapshot(configuration)

    configuration.version = 4

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)

    assert store.version == 5
    assert store.generation == 1


@pytest.mark.parametrize(
    "version",
    [0, -1, True, False, 1.5, "1", None],
)
def test_invalid_version(store, version):
    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(
            ConfigSnapshot(version=version)
        )

    assert not store.is_available


@pytest.mark.parametrize("snapshot", [None, {}, [], "invalid"])
def test_invalid_snapshot_type(store, snapshot):
    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(snapshot)


def test_atomic_replacement(store, configuration):
    store.publish_snapshot(configuration)
    store.publish_snapshot(ConfigSnapshot(version=6))

    snapshot = store.snapshot()

    assert snapshot.version == 6
    assert snapshot.services == {}
    assert snapshot.routes == {}
    assert snapshot.upstreams == {}
    assert snapshot.api_keys == {}


# --- Structural validation ---


def test_service_identifier_mismatch(store, configuration):
    configuration.services["svc_test"].id = "different"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_route_identifier_mismatch(store, configuration):
    configuration.routes["rte_test"].id = "different"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_upstream_identifier_mismatch(store, configuration):
    configuration.upstreams["ups_test"].id = "different"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_api_key_identifier_mismatch(store, configuration):
    configuration.api_keys["key_test"].id = "different"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_orphan_route(store, configuration):
    configuration.routes["rte_test"].service_id = "missing"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_orphan_upstream(store, configuration):
    configuration.upstreams["ups_test"].service_id = "missing"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_empty_key_hash(store, configuration):
    configuration.api_keys["key_test"].key_hash = ""

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_duplicate_key_hash(store, configuration):
    duplicate = deepcopy(
        configuration.api_keys["key_test"]
    )
    duplicate.id = "key_duplicate"

    configuration.api_keys[duplicate.id] = duplicate

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(configuration)


def test_invalid_publication_preserves_previous_snapshot(
    store,
    configuration,
):
    store.publish_snapshot(configuration)

    invalid = deepcopy(configuration)
    invalid.version = 6
    invalid.routes["rte_test"].service_id = "missing"

    with pytest.raises(ConfigurationPublicationError):
        store.publish_snapshot(invalid)

    assert store.version == 5
    assert store.snapshot().routes["rte_test"].service_id == "svc_test"


# --- Snapshot isolation ---


def test_publication_isolates_input(store, configuration):
    store.publish_snapshot(configuration)

    configuration.services["svc_test"].name = "modified"
    configuration.routes["rte_test"].methods.append("DELETE")
    configuration.api_keys["key_test"].scopes.clear()

    snapshot = store.snapshot()

    assert snapshot.services["svc_test"].name == "payment-service"
    assert snapshot.routes["rte_test"].methods == ["GET", "POST"]
    assert snapshot.api_keys["key_test"].scopes == ["payments:read"]


def test_snapshot_isolates_output(store, configuration):
    store.publish_snapshot(configuration)

    snapshot = store.snapshot()
    snapshot.services.clear()
    snapshot.routes["rte_test"].methods.clear()

    current = store.snapshot()

    assert len(current.services) == 1
    assert current.routes["rte_test"].methods == ["GET", "POST"]


def test_captured_snapshot_is_independent(store, configuration):
    store.publish_snapshot(configuration)

    snapshot, generation = store.capture_snapshot()
    snapshot.api_keys.clear()

    assert generation == store.generation
    assert len(store.snapshot().api_keys) == 1


def test_old_snapshot_remains_independent(store, configuration):
    store.publish_snapshot(configuration)

    previous = store.snapshot()

    configuration.version = 6
    configuration.services["svc_test"].name = "updated"
    store.publish_snapshot(configuration)

    assert previous.version == 5
    assert previous.services["svc_test"].name == "payment-service"
    assert store.snapshot().services["svc_test"].name == "updated"


# --- Availability and generation tracking ---


def test_mark_unavailable(store, configuration):
    store.publish_snapshot(configuration)

    generation = store.generation
    store.mark_unavailable()

    assert not store.is_available
    assert store.version == 5
    assert store.generation == generation + 1


def test_unavailable_blocks_runtime_reads(store, configuration):
    store.publish_snapshot(configuration)
    store.mark_unavailable()

    with pytest.raises(ConfigurationUnavailableError):
        store.snapshot()

    with pytest.raises(ConfigurationUnavailableError):
        store.capture_snapshot()

    with pytest.raises(ConfigurationUnavailableError):
        store.get_healthy_upstreams("svc_test")


def test_unavailable_blocks_authentication(
    store,
    configuration,
    raw_key,
):
    store.publish_snapshot(configuration)
    store.mark_unavailable()

    with pytest.raises(ConfigurationUnavailableError):
        store.authenticate_key(raw_key)


def test_republication_restores_availability(store, configuration):
    store.publish_snapshot(configuration)
    store.mark_unavailable()
    store.publish_snapshot(configuration)

    assert store.is_available
    assert store.version == 5


def test_current_generation(store, configuration):
    store.publish_snapshot(configuration)

    assert store.is_current(store.generation)


def test_old_generation(store, configuration):
    store.publish_snapshot(configuration)

    generation = store.generation
    store.publish_snapshot(configuration)

    assert not store.is_current(generation)


def test_generation_unavailable(store, configuration):
    store.publish_snapshot(configuration)
    store.mark_unavailable()

    assert not store.is_current(store.generation)


def test_capture_generation(store, configuration):
    store.publish_snapshot(configuration)

    snapshot, generation = store.capture_snapshot()

    assert snapshot.version == 5
    assert generation == store.generation
    assert store.is_current(generation)


# --- Upstream health ---


def test_new_upstream_starts_unhealthy(store, configuration):
    store.publish_snapshot(configuration)

    assert not store.snapshot().upstreams["ups_test"].healthy
    assert store.get_healthy_upstreams("svc_test") == []


def test_health_update(store, configuration):
    store.publish_snapshot(configuration)

    changed = store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    assert changed
    assert store.snapshot().upstreams["ups_test"].healthy
    assert store.version == 5


def test_unchanged_health_returns_false(store, configuration):
    store.publish_snapshot(configuration)

    assert not store.set_upstream_health(
        "ups_test",
        False,
        expected_generation=store.generation,
    )


def test_missing_upstream_health_update(store, configuration):
    store.publish_snapshot(configuration)

    assert not store.set_upstream_health(
        "missing",
        True,
        expected_generation=store.generation,
    )


def test_disabled_upstream_health_update(store, configuration):
    configuration.upstreams["ups_test"].enabled = False
    store.publish_snapshot(configuration)

    assert not store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )


def test_unavailable_health_update(store, configuration):
    store.publish_snapshot(configuration)
    store.mark_unavailable()

    assert not store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )


def test_stale_health_probe_rejected(store, configuration):
    store.publish_snapshot(configuration)

    generation = store.generation

    configuration.version = 6
    store.publish_snapshot(configuration)

    assert not store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=generation,
    )


def test_health_preserved_for_unchanged_endpoint(
    store,
    configuration,
):
    store.publish_snapshot(configuration)

    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    configuration.version = 6
    store.publish_snapshot(configuration)

    assert store.snapshot().upstreams["ups_test"].healthy


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("url", "http://localhost:9090"),
        ("health_path", "/ready"),
        ("enabled", False),
        ("service_id", "svc_other"),
    ],
)
def test_changed_endpoint_resets_health(
    store,
    configuration,
    attribute,
    value,
):
    store.publish_snapshot(configuration)

    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    configuration.version = 6

    configuration.services["svc_other"] = Service(
        id="svc_other",
        name="other-service",
    )

    setattr(
        configuration.upstreams["ups_test"],
        attribute,
        value,
    )

    store.publish_snapshot(configuration)

    assert not store.snapshot().upstreams["ups_test"].healthy


def test_weight_change_preserves_health(store, configuration):
    store.publish_snapshot(configuration)

    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    configuration.version = 6
    configuration.upstreams["ups_test"].weight = 10

    store.publish_snapshot(configuration)

    upstream = store.snapshot().upstreams["ups_test"]

    assert upstream.healthy
    assert upstream.weight == 10


def test_healthy_upstream_selection(store, configuration):
    store.publish_snapshot(configuration)

    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    upstreams = store.get_healthy_upstreams("svc_test")

    assert len(upstreams) == 1
    assert upstreams[0].id == "ups_test"


def test_missing_service_upstreams(store, configuration):
    store.publish_snapshot(configuration)

    assert store.get_healthy_upstreams("missing") == []


def test_disabled_service_upstreams(store, configuration):
    configuration.services["svc_test"].enabled = False

    store.publish_snapshot(configuration)

    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    assert store.get_healthy_upstreams("svc_test") == []


def test_upstream_output_isolation(store, configuration):
    store.publish_snapshot(configuration)

    store.set_upstream_health(
        "ups_test",
        True,
        expected_generation=store.generation,
    )

    upstreams = store.get_healthy_upstreams("svc_test")
    upstreams[0].healthy = False

    assert store.snapshot().upstreams["ups_test"].healthy


# --- API key authentication ---


def test_valid_api_key(store, configuration, raw_key):
    store.publish_snapshot(configuration)

    record = store.authenticate_key(raw_key)

    assert record is not None
    assert record.id == "key_test"
    assert record.scopes == ["payments:read"]


def test_unknown_api_key(store, configuration):
    store.publish_snapshot(configuration)

    assert store.authenticate_key(generate_api_key()) is None


@pytest.mark.parametrize(
    "invalid_key",
    [
        None,
        123,
        "",
        "invalid",
        "gx_live_" + "a" * 257,
        "gx_live_\u00e9",
        "gx_live_abc def",
        "gx_live_abc\n",
        "gx_live_abc\x00",
        "gx_live_abc\x7f",
    ],
)
def test_malformed_api_key(store, configuration, invalid_key):
    store.publish_snapshot(configuration)

    assert store.authenticate_key(invalid_key) is None


def test_revoked_api_key(store, configuration, raw_key):
    configuration.api_keys["key_test"].revoked = True
    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is None


def test_revocation_after_publication(
    store,
    configuration,
    raw_key,
):
    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is not None

    configuration.version = 6
    configuration.api_keys["key_test"].revoked = True

    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is None


def test_removed_key_after_publication(
    store,
    configuration,
    raw_key,
):
    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is not None

    configuration.version = 6
    configuration.api_keys.clear()

    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is None


def test_expired_api_key(store, configuration, raw_key):
    configuration.api_keys["key_test"].expires_at = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    )

    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is None


def test_future_expiration(store, configuration, raw_key):
    configuration.api_keys["key_test"].expires_at = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    )

    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is not None


def test_naive_expired_key(store, configuration, raw_key):
    expiration = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    ).replace(tzinfo=None)

    configuration.api_keys["key_test"].expires_at = expiration

    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is None


def test_naive_future_expiration(store, configuration, raw_key):
    expiration = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    ).replace(tzinfo=None)

    configuration.api_keys["key_test"].expires_at = expiration

    store.publish_snapshot(configuration)

    assert store.authenticate_key(raw_key) is not None


def test_authentication_output_isolation(
    store,
    configuration,
    raw_key,
):
    store.publish_snapshot(configuration)

    record = store.authenticate_key(raw_key)

    assert record is not None

    record.scopes.clear()
    record.revoked = True

    current = store.authenticate_key(raw_key)

    assert current is not None
    assert current.scopes == ["payments:read"]
    assert not current.revoked


def test_updated_scopes(store, configuration, raw_key):
    store.publish_snapshot(configuration)

    configuration.version = 6
    configuration.api_keys["key_test"].scopes = ["payments:write"]

    store.publish_snapshot(configuration)

    record = store.authenticate_key(raw_key)

    assert record is not None
    assert record.scopes == ["payments:write"]


# --- Concurrent access ---


def test_concurrent_snapshot_reads(store, configuration):
    store.publish_snapshot(configuration)

    def read_snapshot(_):
        snapshot = store.snapshot()

        assert snapshot.version == 5
        assert len(snapshot.services) == 1
        assert len(snapshot.routes) == 1

        return snapshot.version

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(read_snapshot, range(100))
        )

    assert results == [5] * 100


def test_concurrent_authentication(
    store,
    configuration,
    raw_key,
):
    store.publish_snapshot(configuration)

    def authenticate(_):
        record = store.authenticate_key(raw_key)

        assert record is not None

        return record.id

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(authenticate, range(100))
        )

    assert results == ["key_test"] * 100


def test_concurrent_publication_and_reads(store, configuration):
    store.publish_snapshot(configuration)

    def publish_versions():
        for version in range(6, 56):
            candidate = deepcopy(configuration)
            candidate.version = version
            candidate.services["svc_test"].name = str(version)
            candidate.routes["rte_test"].path_prefix = f"/api/v{version}"

            store.publish_snapshot(candidate)

    def read_versions():
        previous_version = 0

        for _ in range(100):
            snapshot = store.snapshot()

            assert snapshot.version >= previous_version
            previous_version = snapshot.version

            if snapshot.version > 5:
                assert (
                    snapshot.services["svc_test"].name
                    == str(snapshot.version)
                )
                assert (
                    snapshot.routes["rte_test"].path_prefix
                    == f"/api/v{snapshot.version}"
                )

    with ThreadPoolExecutor(max_workers=5) as executor:
        writer = executor.submit(publish_versions)

        readers = [
            executor.submit(read_versions)
            for _ in range(4)
        ]

        writer.result(timeout=10)

        for reader in readers:
            reader.result(timeout=10)

    assert store.version == 55


def test_concurrent_health_updates(store, configuration):
    store.publish_snapshot(configuration)

    generation = store.generation

    def update_health(_):
        return store.set_upstream_health(
            "ups_test",
            True,
            expected_generation=generation,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(update_health, range(100))
        )

    assert results.count(True) == 1
    assert store.snapshot().upstreams["ups_test"].healthy