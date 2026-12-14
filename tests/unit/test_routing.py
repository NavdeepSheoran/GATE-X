"""Unit tests for GateX route matching."""

from gatex.models.domain import ConfigSnapshot, Route, Service
from gatex.routing.matcher import match_route, matches_segment_prefix


def test_segment_boundary_matching() -> None:
    assert matches_segment_prefix("/api/users", "/api/users") is True
    assert matches_segment_prefix("/api/users/42", "/api/users") is True
    assert matches_segment_prefix("/api/users-admin", "/api/users") is False


def test_longest_prefix_wins() -> None:
    snap = ConfigSnapshot(
        services={"s1": Service(id="s1", name="svc")},
        routes={
            "r_short": Route(
                id="r_short", service_id="s1", path_prefix="/api", methods=["GET"]
            ),
            "r_long": Route(
                id="r_long", service_id="s1", path_prefix="/api/orders", methods=["GET"]
            ),
        },
    )
    matched = match_route(snap, "GET", "/api/orders/123")
    assert matched is not None
    assert matched.id == "r_long"


def test_unmatched_method_returns_none() -> None:
    snap = ConfigSnapshot(
        services={"s1": Service(id="s1", name="svc")},
        routes={
            "r1": Route(
                id="r1", service_id="s1", path_prefix="/api/items", methods=["GET"]
            ),
        },
    )
    assert match_route(snap, "POST", "/api/items") is None

