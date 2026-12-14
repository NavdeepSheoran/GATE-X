"""Unit tests for RoundRobinBalancer and WeightedRoundRobinBalancer."""

from collections import Counter

from gatex.models.domain import Upstream
from gatex.routing.balancer import RoundRobinBalancer, WeightedRoundRobinBalancer


def test_round_robin_300_requests_equal_distribution() -> None:
    balancer = RoundRobinBalancer()
    upstreams = [
        Upstream(id="u1", service_id="s1", url="http://localhost:8001"),
        Upstream(id="u2", service_id="s1", url="http://localhost:8002"),
        Upstream(id="u3", service_id="s1", url="http://localhost:8003"),
    ]
    counts = Counter(balancer.select("s1", upstreams).id for _ in range(300))
    assert counts == {"u1": 100, "u2": 100, "u3": 100}


def test_weighted_round_robin_distribution() -> None:
    balancer = WeightedRoundRobinBalancer()
    upstreams = [
        Upstream(id="u1", service_id="s1", url="http://localhost:8001", weight=3),
        Upstream(id="u2", service_id="s1", url="http://localhost:8002", weight=2),
        Upstream(id="u3", service_id="s1", url="http://localhost:8003", weight=1),
    ]
    counts = Counter(balancer.select("s1", upstreams).id for _ in range(600))
    assert counts == {"u1": 300, "u2": 200, "u3": 100}


def test_removed_upstream_gets_no_traffic() -> None:
    balancer = WeightedRoundRobinBalancer()
    u1 = Upstream(id="u1", service_id="s1", url="http://localhost:8001", weight=1)
    u2 = Upstream(id="u2", service_id="s1", url="http://localhost:8002", weight=1)
    assert balancer.select("s1", [u1, u2]) is not None
    selected = [balancer.select("s1", [u1]).id for _ in range(10)]
    assert all(uid == "u1" for uid in selected)

