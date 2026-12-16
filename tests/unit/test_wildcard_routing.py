"""Regression tests for wildcard routing consistency."""

import pytest

from gatex.admin.store import ConfigStore
from gatex.models.domain import ConfigSnapshot, Route, Service
from gatex.routing.matcher import match_route


@pytest.fixture
def store():
    return ConfigStore(
        key_pepper="wildcard-test-pepper",
        allowed_hosts={"localhost"},
    )


@pytest.fixture
def service(store):
    return store.create_service("wildcard-service")


@pytest.mark.parametrize(
    "methods",
    [
        ["*"],
        ["ANY"],
        ["any"],
        [" any "],
        [" * "],
        ["GET", "*"],
        ["POST", "ANY"],
        ["GET", "*", "ANY", "POST"],
    ],
)
def test_wildcard_normalization(store, service, methods):
    route = store.create_route(
        service.id,
        "/api/wildcard",
        methods,
    )

    assert route.methods == ["ANY"]


@pytest.mark.parametrize(
    ("existing_methods", "new_methods"),
    [
        (["ANY"], ["GET"]),
        (["*"], ["GET"]),
        (["GET"], ["ANY"]),
        (["GET"], ["*"]),
        (["ANY"], ["ANY"]),
        (["ANY"], ["*"]),
        (["*"], ["ANY"]),
        (["*"], ["*"]),
        (["any"], ["POST"]),
        (["POST"], ["any"]),
        (["GET", "*"], ["DELETE"]),
        (["PATCH"], ["POST", "*"]),
    ],
)
def test_wildcard_conflicts(
    store,
    service,
    existing_methods,
    new_methods,
):
    original = store.create_route(
        service.id,
        "/api/wildcard",
        existing_methods,
    )

    version = store.snapshot().version

    with pytest.raises(ValueError, match="Route conflict"):
        store.create_route(
            service.id,
            "/api/wildcard",
            new_methods,
        )

    assert store.snapshot().version == version
    assert list(store.snapshot().routes.values()) == [original]


@pytest.mark.parametrize("legacy_method", ["*", "ANY", "any"])
def test_legacy_wildcard_conflict(
    store,
    service,
    legacy_method,
):
    route = store.create_route(
        service.id,
        "/api/legacy",
        ["GET"],
    )

    # Simulate a previously stored wildcard representation.
    route.methods = [legacy_method]

    with pytest.raises(ValueError, match="Route conflict"):
        store.create_route(
            service.id,
            "/api/legacy",
            ["POST"],
        )


def test_disjoint_methods_allowed(store, service):
    first = store.create_route(
        service.id,
        "/api/users",
        ["GET"],
    )

    second = store.create_route(
        service.id,
        "/api/users",
        ["POST"],
    )

    assert first.id != second.id
    assert len(store.snapshot().routes) == 2


def test_disabled_wildcard_does_not_block_route(store, service):
    store.create_route(
        service.id,
        "/api/users",
        ["*"],
        enabled=False,
    )

    route = store.create_route(
        service.id,
        "/api/users",
        ["GET"],
    )

    assert route.enabled is True
    assert len(store.snapshot().routes) == 2


def test_enabled_wildcard_blocks_disabled_new_route(store, service):
    store.create_route(
        service.id,
        "/api/users",
        ["*"],
    )

    with pytest.raises(ValueError, match="Route conflict"):
        store.create_route(
            service.id,
            "/api/users",
            ["GET"],
            enabled=False,
        )


def test_nested_wildcard_prefixes_allowed(store, service):
    parent = store.create_route(
        service.id,
        "/api",
        ["*"],
    )

    child = store.create_route(
        service.id,
        "/api/users",
        ["*"],
    )

    snapshot = store.snapshot()

    assert match_route(snapshot, "GET", "/api/users") == child
    assert match_route(snapshot, "POST", "/api/orders") == parent


def test_trailing_slash_cannot_bypass_conflict(store, service):
    store.create_route(
        service.id,
        "/api/users/",
        ["*"],
    )

    with pytest.raises(ValueError, match="Route conflict"):
        store.create_route(
            service.id,
            "/api/users",
            ["GET"],
        )


def test_cross_service_wildcard_conflict(store, service):
    other_service = store.create_service("second-service")

    store.create_route(
        service.id,
        "/api/shared",
        ["*"],
    )

    with pytest.raises(ValueError, match="Route conflict"):
        store.create_route(
            other_service.id,
            "/api/shared",
            ["POST"],
        )


@pytest.mark.parametrize("wildcard", ["ANY", "*", "any"])
@pytest.mark.parametrize(
    "method",
    [
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "HEAD",
        "OPTIONS",
    ],
)
def test_matcher_supports_wildcards(wildcard, method):
    service = Service(id="s1", name="test-service")

    route = Route(
        id="r1",
        service_id=service.id,
        path_prefix="/api/users",
        methods=[wildcard],
    )

    snapshot = ConfigSnapshot(
        services={service.id: service},
        routes={route.id: route},
    )

    assert match_route(
        snapshot,
        method,
        "/api/users/42",
    ) == route


@pytest.mark.parametrize("wildcard", ["ANY", "*"])
def test_wildcard_preserves_segment_boundary(wildcard):
    service = Service(id="s1", name="test-service")

    route = Route(
        id="r1",
        service_id=service.id,
        path_prefix="/api/users",
        methods=[wildcard],
    )

    snapshot = ConfigSnapshot(
        services={service.id: service},
        routes={route.id: route},
    )

    assert match_route(
        snapshot,
        "GET",
        "/api/users-admin",
    ) is None


def test_duplicate_methods_normalized(store, service):
    route = store.create_route(
        service.id,
        "/api/users",
        ["get", "GET", " POST ", "post"],
    )

    assert route.methods == ["GET", "POST"]